"""
Azure SQL temp-table extractor: Temp_Tables / Insert_Statements / Dependency_Graph.

Databricks: run this in its own cell first, then run the script.
    %pip install sqlglot openpyxl

How it works: sqlglot tokenizes and parses the SQL only to UNDERSTAND it. The SQL
written to Excel is cut from your original file and spliced, never regenerated,
so casing, comments inside statements and formatting are preserved.
"""

# ==========================================================
# CONFIGURATION VARIABLES  (edit only this section)
# ==========================================================
INPUT_SQL_PATH = "/dbfs/FileStore/input/sample.sql"            # /dbfs/, dbfs:/, /Volumes/, /Workspace/
OUTPUT_EXCEL_PATH = "/dbfs/FileStore/output/extracted_tables.xlsx"
LOG_FILE_PATH = "/dbfs/FileStore/output/extraction.log"        # "" = no log file

# Applied to the extracted SQL: removals first, then replacements. Empty = do nothing.
REPLACEMENT_DICT = {
    "details_all": "ALL_Outputs",
    "old_column": "new_column",
}
REMOVE_WORDS_LIST = [
    "${env}.",
    "${temp.schema}.",
]
CASE_SENSITIVE_MATCHING = False   # False: details_all also matches Details_All. Values are written exactly as typed.
WHOLE_WORD_REPLACEMENT = True     # True: "details_all" does not change "my_details_all_v2"

# What counts as a temp table (besides #t, ##t and CREATE TEMP TABLE)
TEMP_SCHEMAS = ["${temp.schema}", "tempdb"]   # any table qualified with one of these
TREAT_DROP_CREATE_AS_TEMP = True              # any table that is both DROPped and CREATEd in the file
EXTRA_TEMP_TABLES = []                        # force-include table names, e.g. ["stg_sales"]

SQL_DIALECT = "tsql"
INPUT_ENCODING = "utf-8"          # UTF-8/UTF-16 byte-order marks are detected automatically
LOG_LEVEL = "INFO"

# Query names: a column like  SELECT 'query_name_1' AS reason, ...  names the query.
USE_QUERY_NAME_AS_PRE_TABLE = True   # pre_table = that name (falls back to the table name if there is none)
QUERY_NAME_ALIAS = "reason"          # alias of the string-literal column that holds the query name
INCLUDE_STANDALONE_QUERIES = True    # also export plain SELECTs that carry a query name (no table created)
INSERT_VALUES_TEMP_ONLY = False      # False: every INSERT..VALUES goes to Insert_Statements, any target table

INCLUDE_DROP_STATEMENTS = True
INCLUDE_CLEANUP_DROPS = False     # DROPs that are never followed by a re-create (end-of-script cleanup)
ENABLE_RECURSIVE_CTE = True
INLINE_ROOT_TABLES = False        # False: matches your example (independent tables are referenced by name).
                                  # True: independent tables become CTEs too (self-contained queries).
INLINE_CREATE_INSERT_TABLES = False  # True: also turn CREATE TABLE(cols)+one INSERT..SELECT into a CTE
                                     # (column type conversions of the table definition are then lost)
EXTRACT_INTERMEDIATE_TABLES = True   # False: export only tables that nothing else depends on
GENERATE_DEPENDENCY_GRAPH = True     # False: third sheet has headers only
INCLUDE_ALL_DEPENDENCY_PATHS = True  # False: longest path only
MAX_DEPENDENCY_PATHS = 10000         # per table
ENABLE_EXCEL_FORMATTING = True
# Original casing and formatting are always preserved (there is no reformatting mode).

# ==========================================================
# IMPLEMENTATION
# ==========================================================
import io
import logging
import os
import re
import shutil
import tempfile
import textwrap
from collections import namedtuple

import sqlglot
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

log = logging.getLogger("temp_table_extractor")
HASH = "\u0166"  # same-length stand-in for '#' so sqlglot treats temp names as plain identifiers
Frag = namedtuple("Frag", "text masked")  # original text and its masked twin (always same length)

STARTERS = {"SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "TRUNCATE", "MERGE",
            "DECLARE", "SET", "EXEC", "EXECUTE", "IF", "WHILE", "PRINT", "RAISERROR", "USE", "WITH",
            "GRANT", "RETURN", "THROW", "COMMIT", "ROLLBACK"}
MAIN_VERBS = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"}
# words that cannot be used as a CTE name without quoting
RESERVED = {"TOP", "USER", "ORDER", "GROUP", "TABLE", "SELECT", "FROM", "WHERE", "KEY", "INDEX", "VIEW", "CASE",
            "END", "ALL", "ANY", "AS", "BY", "COLUMN", "CURRENT", "DEFAULT", "FILE", "FOR", "FULL", "IN", "INNER",
            "INTO", "IS", "JOIN", "LEFT", "LIKE", "NOT", "NULL", "ON", "OR", "OUTER", "PRIMARY", "RIGHT", "SET",
            "UNION", "UNIQUE", "UPDATE", "VALUES", "WITH", "DATABASE", "SCHEMA", "PERCENT", "PLAN", "EXISTS"}


# ---------------------------------------------------------- source and tokens
class Source:
    def __init__(self, text):
        self.text = text
        self.placeholders = {}

        def mask_var(m):  # ${env} / $(var) -> unique identifier of identical length
            value = m.group(0)
            if value not in self.placeholders:
                n = len(self.placeholders)
                self.placeholders[value] = ("\u01a4" + str(n).rjust(len(value) - 1, "0"))[:len(value)]
            return self.placeholders[value]

        masked = re.sub(r"\$\{[^}\r\n]*\}|\$\([^)\r\n]*\)", mask_var, text).replace("#", HASH)
        masked = re.sub(r"`([^`\n]*)`", r"[\1]", masked)  # Databricks backticks -> brackets (same length)
        # GO batch separators become semicolons
        self.masked = re.sub(r"(?im)^([ \t]*)GO([ \t]*\d*[ \t]*)(?=\r?$)",
                             lambda m: m.group(1) + "; " + " " * len(m.group(2)), masked)
        self.reverse = {v: k for k, v in self.placeholders.items()}

    def unmask(self, s):
        for fake, real in self.reverse.items():
            s = s.replace(fake, real)
        return s.replace(HASH, "#")


def tokenize(sql):
    base = Dialect.get_or_raise(SQL_DIALECT).tokenizer_class

    class NoCommandTokenizer(base):  # stop sqlglot swallowing the rest of a line/file as a "command"
        COMMANDS = set()

    return NoCommandTokenizer(dialect=SQL_DIALECT).tokenize(sql)


def kw(tok):
    """Upper-case keyword text; '' for strings and quoted identifiers."""
    if tok is None or tok.token_type.name in ("STRING", "NATIONAL_STRING", "IDENTIFIER"):
        return ""
    return tok.text.upper()


def at(tokens, i):
    return kw(tokens[i]) if 0 <= i < len(tokens) else ""


def depths(tokens):
    """Parenthesis depth of every token."""
    out, d = [], 0
    for t in tokens:
        if kw(t) == ")":
            d -= 1
        out.append(d)
        if kw(t) == "(":
            d += 1
    return out


def starts_new_statement(word, tokens, i, cur, seen, has_cte):
    if not cur or word not in STARTERS:
        return False
    head, prev = kw(cur[0]), kw(cur[-1])
    if prev in {".", ",", "=", "AS", "UNION", "ALL", "EXCEPT", "INTERSECT", "FOR", "THEN", "GRANT"}:
        return False
    if head == "MERGE":  # T-SQL requires MERGE to end with ';'
        return False
    if head == "IF" and not seen & (STARTERS - {"IF"}):
        return False
    if word == "IF" and prev in {"TABLE", "VIEW", "PROCEDURE", "PROC", "INDEX", "FUNCTION", "SCHEMA", "COLUMN"}:
        return False
    if word == "WITH":  # a CTE, not a table hint or table option
        return at(tokens, i + 1) not in ("", "(") and at(tokens, i + 2) in ("AS", "(") \
            or (at(tokens, i + 1) == "" and at(tokens, i + 2) in ("AS", "("))
    if has_cte and not seen & MAIN_VERBS:
        return False
    if word in ("UPDATE", "DELETE") and prev == "ON":
        return False
    if word == "SET" and "UPDATE" in seen and "SET" not in seen:
        return False
    if head == "ALTER" and word in ("SET", "DROP"):
        return False
    if word in ("SELECT", "EXEC", "EXECUTE") and "INSERT" in seen and not seen & {"VALUES", "SELECT", "EXEC", "EXECUTE"}:
        return False
    return True


def split_statements(tokens):
    statements, cur, seen = [], [], set()
    depth = case = 0
    has_cte = False
    i = 0

    def flush():
        nonlocal cur, seen, has_cte, case
        if cur:
            statements.append(cur)
        cur, seen, has_cte, case = [], set(), False, 0

    while i < len(tokens):
        tok, word = tokens[i], kw(tokens[i])
        if depth == 0:
            if word == ";":
                flush()
                i += 1
                continue
            if word == "CASE":
                case += 1
            elif word == "END" and case:
                case -= 1
            elif word in ("BEGIN", "END", "ELSE"):
                # keep IF OBJECT_ID(..) IS NOT NULL BEGIN DROP TABLE x END together
                if word == "BEGIN" and cur and kw(cur[0]) == "IF" and at(tokens, i + 1) == "DROP":
                    end = next((j for j in range(i + 1, len(tokens)) if kw(tokens[j]) == "END"), None)
                    if end is not None:
                        cur.extend(tokens[i:end + 1])
                        flush()
                        i = end + 1
                        continue
                flush()
                i += 2 if at(tokens, i + 1) in ("TRY", "CATCH", "TRAN", "TRANSACTION") else 1
                continue
            elif starts_new_statement(word, tokens, i, cur, seen, has_cte):
                flush()
            if word == "WITH" and (not cur or kw(cur[-1]) == "AS") and at(tokens, i + 2) in ("AS", "("):
                has_cte = True
            seen.add(word)
        if word == "(":
            depth += 1
        elif word == ")":
            depth = max(depth - 1, 0)
        cur.append(tok)
        i += 1
    flush()
    return statements


# ---------------------------------------------------------- names and fragments
def clean_name(source, tok):
    s = tok.text
    if len(s) > 1 and s[0] in '["' and s[-1] in ']"':
        s = s[1:-1]
    return source.unmask(s)


def read_name(source, tokens, i):
    """Read [db.][schema.]name -> (name, [qualifiers], next_index)."""
    parts = []
    while i < len(tokens):
        if kw(tokens[i]) == ".":
            parts.append("")
            i += 1
            continue
        parts.append(clean_name(source, tokens[i]))
        i += 1
        if at(tokens, i) == ".":
            i += 1
            continue
        if at(tokens, i) == "..":
            parts.append("")
            i += 1
            continue
        break
    return (parts[-1] if parts else ""), parts[:-1], i


def frag(source, start, end):
    """Slice [start, end] inclusive, extended back to the line start if only indentation precedes."""
    line = source.text.rfind("\n", 0, start) + 1
    if not source.text[line:start].strip():
        start = line
    return Frag(source.text[start:end + 1], source.masked[start:end + 1])


def cut(source, tokens, first, last):
    """Fragment of a token list with tokens first..last (inclusive) removed."""
    if first == 0:
        return frag(source, tokens[last + 1].start, tokens[-1].end)
    left = frag(source, tokens[0].start, tokens[first - 1].end)
    if last + 1 >= len(tokens):
        return left
    a, b = tokens[last].end + 1, tokens[-1].end + 1
    return Frag(left.text + source.text[a:b], left.masked + source.masked[a:b])


def tidy(text):
    """Dedent a block, unless that would alter a multi-line string literal."""
    if any(m.group(0).count("\n") for m in re.finditer(r"'(?:[^']|'')*'", text)):
        return text.strip(), False
    return textwrap.dedent(text).strip(), True


def terminate(sql):
    sql = sql.rstrip()
    return sql if sql.endswith(";") else sql + ";"


# ---------------------------------------------------------- statement analysis
class Query:
    """One SELECT that fills a temp table (CTAS, SELECT INTO or INSERT..SELECT)."""

    def __init__(self, seq, head, ctes, main, body):
        self.seq, self.head, self.ctes, self.main, self.body = seq, head, ctes, main, body
        self.refs, self.variables, self.deps = [], set(), {}
        self.unsafe = None


class Definition:
    def __init__(self, key, name, schema, seq, kind, statement):
        self.key, self.name, self.schema, self.seq, self.kind = key, name, schema, seq, kind
        self.statement = statement  # CREATE text for column-list tables
        self.columns = []
        self.drops, self.queries = [], []
        self.query_name = None
        self.cleanup = []

    @property
    def deps(self):
        merged = {}
        for q in self.queries:
            merged.update(q.deps)
        return merged


def main_verb(tokens, depth):
    head = at(tokens, 0)
    if head in ("WITH", "IF"):
        return next(((kw(t), i) for i, t in enumerate(tokens)
                     if depth[i] == 0 and kw(t) in MAIN_VERBS | {"DROP", "CREATE"}), (head, 0))
    return head, 0


def classify(source, tokens):
    d = depths(tokens)
    verb, v = main_verb(tokens, d)
    info = {"kind": "other", "targets": [], "verb": verb, "v": v, "depth": d}
    top = [(i, kw(t)) for i, t in enumerate(tokens) if d[i] == 0]

    drop = next((i for i, t in enumerate(tokens) if kw(t) == "DROP" and at(tokens, i + 1) in ("TABLE", "VIEW")), None)
    if drop is not None and verb != "CREATE":
        i, if_exists = drop + 2, False
        if at(tokens, i) == "IF" and at(tokens, i + 1) == "EXISTS":
            i, if_exists = i + 2, True
        while i < len(tokens):
            name, schema, i = read_name(source, tokens, i)
            info["targets"].append((name, schema))
            if at(tokens, i) != ",":
                break
            i += 1
        info.update(kind="drop", if_exists=if_exists)
        return info

    if verb == "CREATE":
        table = next((i for i in range(v + 1, min(v + 7, len(tokens))) if kw(tokens[i]) in ("TABLE", "VIEW")), None)
        if table is None or "EXTERNAL" in [kw(t) for t in tokens[v:table]]:
            return info
        i = table + 1
        if at(tokens, i) == "IF":
            i += 3
        name, schema, i = read_name(source, tokens, i)
        info["targets"] = [(name, schema)]
        info["temp_keyword"] = any(kw(t) in ("TEMP", "TEMPORARY") for t in tokens[v:table])
        as_pos = next((j for j, w in top if j >= i and w == "AS" and at(tokens, j + 1) in ("SELECT", "WITH", "(")), None)
        info.update(kind="create" if as_pos is None else "ctas", as_pos=as_pos, after_name=i,
                    query_name=find_query_name(source, tokens))
        return info

    if verb == "SELECT":
        into = next((i for i, w in top if w == "INTO"), None)
        if into is not None:
            name, schema, end = read_name(source, tokens, into + 1)
            info.update(kind="select_into", targets=[(name, schema)], into=(into, end - 1),
                        query_name=find_query_name(source, tokens))
        else:
            info["kind"] = "select"
        info["query_name"] = find_query_name(source, tokens)
        return info

    if verb == "INSERT":
        i = v + 1 + (at(tokens, v + 1) == "INTO")
        name, schema, i = read_name(source, tokens, i)
        info["targets"] = [(name, schema)]
        columns = []
        if at(tokens, i) == "(" and at(tokens, i + 1) not in ("SELECT", "WITH"):
            close = next(j for j in range(i + 1, len(tokens)) if kw(tokens[j]) == ")" and d[j] == d[i])
            columns = [clean_name(source, t) for t in tokens[i + 1:close] if kw(t) != ","]
            i = close + 1
        words = [w for j, w in top if j >= i]
        if "VALUES" in words:
            info["kind"] = "insert_values"
        elif "SELECT" in words or (at(tokens, i) == "(" and at(tokens, i + 1) in ("SELECT", "WITH")):
            info["kind"] = "insert_select"
        else:
            info["kind"] = "insert_other"
        info.update(columns=columns, source_pos=i)
        return info

    if verb in ("UPDATE", "DELETE", "MERGE", "TRUNCATE", "ALTER"):
        i = v + 1
        while at(tokens, i) in ("FROM", "INTO", "TABLE"):
            i += 1
        if at(tokens, i) == "TOP":
            i = next((j + 1 for j in range(i, len(tokens)) if kw(tokens[j]) == ")"), i + 1)
        name, schema, _ = read_name(source, tokens, i)
        info.update(kind="modify", targets=[(name, schema)])
        if verb in ("UPDATE", "DELETE"):  # UPDATE alias ... FROM #t alias
            for j in range(len(tokens)):
                if at(tokens, j) in ("FROM", "JOIN"):
                    real, rs, k = read_name(source, tokens, j + 1)
                    k += at(tokens, k) == "AS"
                    if k < len(tokens) and clean_name(source, tokens[k]).lower() == name.lower():
                        info["targets"].append((real, rs))
    elif verb in ("EXEC", "EXECUTE"):
        info["kind"] = "dynamic"
    return info


def find_query_name(source, tokens):
    """'query_name_1' AS reason  (or  reason = 'query_name_1')  ->  query_name_1"""
    alias = QUERY_NAME_ALIAS.lower()
    strings = ("STRING", "NATIONAL_STRING")
    for i, t in enumerate(tokens):
        if t.token_type.name in strings:
            j = i + 1 + (at(tokens, i + 1) == "AS")
            if j < len(tokens) and clean_name(source, tokens[j]).lower() == alias:
                return source.unmask(t.text).strip()
        elif i + 2 < len(tokens) and clean_name(source, t).lower() == alias and at(tokens, i + 1) == "=" \
                and tokens[i + 2].token_type.name in strings:
            return source.unmask(tokens[i + 2].text).strip()
    return None


def split_ctes(source, tokens):
    """WITH a AS (..), b (c1) AS (..) <rest>  ->  ([(name, columns, body)], index of rest)."""
    if at(tokens, 0) != "WITH":
        return [], 0
    d, ctes, i = depths(tokens), [], 1

    def closing(j):
        return next(k for k in range(j + 1, len(tokens)) if kw(tokens[k]) == ")" and d[k] == d[j])

    while True:
        name, columns = clean_name(source, tokens[i]), ""
        i += 1
        if at(tokens, i) == "(":
            c = closing(i)
            columns = " " + source.text[tokens[i].start:tokens[c].end + 1]
            i = c + 1
        i += 1  # AS
        c = closing(i)
        ctes.append((name, columns, frag(source, tokens[i + 1].start, tokens[c - 1].end)))
        i = c + 1
        if at(tokens, i) != ",":
            return ctes, i
        i += 1


def make_query(source, tokens, info, seq):
    head = None
    if info["kind"] == "ctas":
        a = info["as_pos"]
        head = frag(source, tokens[0].start, tokens[a].end)
        q = tokens[a + 1:]
        if at(q, 0) == "(" and at(q, len(q) - 1) == ")":
            q = q[1:-1]
        ctes, r = split_ctes(source, q)
        main = body = frag(source, q[r].start, q[-1].end)
    else:
        ctes, r = split_ctes(source, tokens)
        rest = tokens[r:]
        main = frag(source, rest[0].start, rest[-1].end)
        if info["kind"] == "select":
            body = main
        elif info["kind"] == "select_into":
            a, b = info["into"]
            body = cut(source, rest, a - r, b - r)
        else:  # insert_select
            body = frag(source, tokens[info["source_pos"]].start, tokens[-1].end)
    query = Query(seq, head, ctes, main, body)
    analyse_query(source, query)
    return query


def analyse_query(source, query):
    """Collect table references and spot constructs that make inlining unsafe."""
    sql = body_with_ctes(query)
    local = {name.lower() for name, _, _ in query.ctes}
    refs = []
    try:
        tree = sqlglot.parse_one(sql, read=SQL_DIALECT)
        if isinstance(tree, exp.Command):
            raise ValueError("parsed only as an opaque command")
        for t in tree.find_all(exp.Table):
            if t.name:
                qualifiers = [source.unmask(p) for p in (t.catalog, t.db) if p]
                refs.append((source.unmask(t.name), qualifiers))
    except Exception as error:  # keep going: fall back to a token scan for references
        query.unsafe = "SQL could not be fully parsed (%s)" % str(error).splitlines()[0][:150]
        toks = tokenize(sql)
        for i in range(len(toks)):
            if at(toks, i) in ("FROM", "JOIN", "APPLY") and at(toks, i + 1) not in ("(", ""):
                name, qualifiers, _ = read_name(source, toks, i + 1)
                refs.append((name, qualifiers))
    query.refs = [(n, s) for n, s in refs if s or n.lower() not in local]

    toks = tokenize(query.body.masked)
    d = depths(toks)
    top = [kw(t) for i, t in enumerate(toks) if d[i] == 0]
    words = [kw(t) for t in toks]
    query.variables = {clean_name(source, toks[i + 1]).lower() for i in range(len(toks) - 1) if words[i] == "@"}
    order = any(a == "ORDER" and b == "BY" for a, b in zip(top, top[1:]))
    if "TOP" in words and "ORDER" not in words:
        query.unsafe = "TOP without ORDER BY (a re-run may return different rows)"
    elif order and "TOP" not in top and "OFFSET" not in top:
        query.unsafe = "ORDER BY without TOP/OFFSET is invalid inside a CTE"
    elif "OPTION" in top or "FOR" in top:
        query.unsafe = "OPTION/FOR clause is invalid inside a CTE"
    elif set(words) & {"NEWID", "RAND", "NEWSEQUENTIALID", "IDENTITY"}:
        query.unsafe = "NEWID/RAND/IDENTITY cannot be safely inlined"
    if set(words) & {"GETDATE", "SYSDATETIME", "GETUTCDATE", "CURRENT_TIMESTAMP"}:
        log.warning("Statement %d uses the current date/time; a CTE evaluates it at run time.", query.seq)


def body_with_ctes(query):
    if not query.ctes:
        return query.body.masked
    parts = ["%s%s AS (%s)" % (n.replace("#", HASH), c.replace("#", HASH), b.masked) for n, c, b in query.ctes]
    return "WITH " + ",\n".join(parts) + "\n" + query.body.masked


# ---------------------------------------------------------- model
class Model:
    def __init__(self, source):
        self.source = source
        self.versions = {}   # key -> [Definition]
        self.mods = {}       # table key -> [statement numbers that change it]
        self.var_sets = {}   # variable -> [statement numbers that assign it]
        self.inserts = []    # (table name, original statement)
        self.standalone = []  # (seq, Definition) for plain named SELECTs
        self.unresolved = {}  # key -> {names}
        self.level, self.cyclic = {}, set()
        self.temp_schemas = {s.lower() for s in TEMP_SCHEMAS}

    def is_temp_syntax(self, name, qualifiers, info):
        return (name.startswith("#") or info.get("temp_keyword", False)
                or any(q.lower() in self.temp_schemas for q in qualifiers)
                or name.lower() in {n.lower() for n in EXTRA_TEMP_TABLES})


def build_model(source):
    statements = split_statements(tokenize(source.masked))
    log.info("SQL statements identified: %d", len(statements))
    model, parsed = Model(source), []
    kinds = {}
    for seq, tokens in enumerate(statements):
        text = source.text[tokens[0].start:tokens[-1].end + 1]
        line = source.text.count("\n", 0, tokens[0].start) + 1
        try:
            parsed.append((seq, line, tokens, text, classify(source, tokens)))
            kinds[parsed[-1][4]["kind"]] = kinds.get(parsed[-1][4]["kind"], 0) + 1
            if parsed[-1][4]["kind"] == "other":
                log.debug("Line %d not recognised as table SQL: %s", line, text[:80].replace("\n", " "))
        except Exception as error:
            log.error("Line %d: statement could not be analysed (%s). SQL:\n%s", line, error, text)

    log.info("Statement kinds: %s", ", ".join("%s=%d" % kv for kv in sorted(kinds.items())))
    temp, dropped, created = set(), set(), set()
    for _, _, _, _, info in parsed:
        for name, qualifiers in info["targets"]:
            if info["kind"] == "drop":
                dropped.add(name.lower())
            if info["kind"] in ("ctas", "create", "select_into"):
                created.add(name.lower())
            if model.is_temp_syntax(name, qualifiers, info):
                temp.add(name.lower())
    if TREAT_DROP_CREATE_AS_TEMP:
        temp |= dropped & created

    active, pending_drops = {}, {}
    for seq, line, tokens, text, info in parsed:
        try:
            process_statement(model, temp, active, pending_drops, seq, line, tokens, text, info)
        except Exception as error:
            log.error("Line %d: skipped from transformation (%s). SQL:\n%s", line, error, text)

    for key, drops in pending_drops.items():
        if key not in model.versions:
            log.warning("DROP of '%s' found but the table is never created in this file.", key)
        elif INCLUDE_CLEANUP_DROPS and INCLUDE_DROP_STATEMENTS:
            model.versions[key][-1].cleanup = drops
        else:
            log.info("Cleanup DROP of '%s' not added to its logic (INCLUDE_CLEANUP_DROPS=False).", key)

    # forward references (used before created): keep the edge so cycles are visible, never inline
    for key, definitions in model.versions.items():
        for definition in definitions:
            for query in definition.queries:
                for dep, target in list(query.deps.items()):
                    if target is None:
                        if dep in model.versions:
                            query.deps[dep] = model.versions[dep][0]
                            query.unsafe = "'%s' is used before it is created" % dep
                            log.warning("'%s' references '%s' before it is created.", definition.name, dep)
                        else:
                            del query.deps[dep]
                            model.unresolved.setdefault(key, set()).add(dep)
                            log.warning("Unresolved dependency: '%s' -> '%s'", definition.name, dep)
    return model


def process_statement(model, temp, active, pending_drops, seq, line, tokens, text, info):
    kind, source = info["kind"], model.source
    words = [kw(t) for t in tokens]
    if words[0] in ("SET", "SELECT", "DECLARE"):
        for i in range(len(tokens) - 2):
            if words[i] == "@" and words[i + 2].endswith("="):
                model.var_sets.setdefault(clean_name(source, tokens[i + 1]).lower(), []).append(seq)
    if kind == "dynamic":
        log.warning("Line %d: EXEC / dynamic SQL is not analysed; check it manually:\n%s", line, text)
        return

    if kind == "drop":
        for name, qualifiers in info["targets"]:
            key = name.lower()
            model.mods.setdefault(key, []).append(seq)
            if key in temp:
                single = len(info["targets"]) == 1
                sql = text if single else "DROP TABLE %s%s" % (
                    "IF EXISTS " if info["if_exists"] else "", ".".join(qualifiers + [name]))
                pending_drops.setdefault(key, []).append(terminate(sql))
                active.pop(key, None)
        return

    for name, qualifiers in info["targets"]:
        key = name.lower()
        if kind in ("modify", "insert_values", "insert_select", "insert_other"):
            model.mods.setdefault(key, []).append(seq)

    if kind == "select":
        if INCLUDE_STANDALONE_QUERIES and info.get("query_name"):
            pseudo = Definition("\0query%d" % seq, info["query_name"], "", seq, "select", "")
            pseudo.query_name = info["query_name"]
            attach_query(model, temp, active, pseudo, make_query(source, tokens, info, seq))
            model.standalone.append((seq, pseudo))
        return
    if not info["targets"]:
        return
    if kind == "insert_values" and not INSERT_VALUES_TEMP_ONLY:
        model.inserts.append((info["targets"][0][0], terminate(text)))
        return
    name, qualifiers = info["targets"][0]
    key = name.lower()
    if key not in temp:
        return

    if kind == "insert_values":
        model.inserts.append((name, terminate(text)))
        return

    if kind in ("ctas", "create", "select_into"):
        schema = ".".join(qualifiers)
        definition = Definition(key, name, schema, seq, kind, terminate(text))
        definition.query_name = info.get("query_name")
        if kind == "create":
            i = info["after_name"]
            d = info["depth"]
            if at(tokens, i) == "(":
                definition.columns = [clean_name(source, tokens[j + 1]) for j in range(i, len(tokens) - 1)
                                      if d[j + 1] == 1 and (j == i or (words[j] == "," and d[j] == 1))
                                      and words[j + 1] not in ("CONSTRAINT", "PRIMARY", "UNIQUE", "INDEX")]
        definition.drops = pending_drops.pop(key, [])
        if key in model.versions:
            log.warning("'%s' is created more than once; all versions are listed in one row.", name)
        model.versions.setdefault(key, []).append(definition)
        if kind != "create":
            attach_query(model, temp, active, definition, make_query(source, tokens, info, seq))
        active[key] = definition
        return

    if kind == "insert_select":
        definition = active.get(key)
        if definition is None:
            log.warning("Line %d: INSERT..SELECT into '%s' without a known CREATE:\n%s", line, name, text)
            return
        query = make_query(source, tokens, info, seq)
        query.insert_columns = info["columns"]
        attach_query(model, temp, active, definition, query)
        return

    if kind in ("modify", "insert_other"):
        log.warning("Line %d: '%s' is changed after creation (not part of either sheet):\n%s", line, name, text)


def attach_query(model, temp, active, definition, query):
    definition.queries.append(query)
    for name, qualifiers in query.refs:
        key = name.lower()
        if key not in temp:
            if name.startswith("#") and key != definition.key:
                model.unresolved.setdefault(definition.key, set()).add(name)
                log.warning("Unresolved dependency: '%s' uses temp table '%s' that is never created.",
                            definition.name, name)
            continue
        target = active.get(key)
        allowed = model.temp_schemas | {"", "tempdb", "dbo" if "tempdb" in qualifiers else ""}
        if target is not None:
            allowed.add(target.schema.lower())
        if qualifiers and qualifiers[-1].lower() not in allowed:
            continue  # same name in another schema = a permanent table
        if key == definition.key:
            if target is not None and target is not definition:
                query.unsafe = "reads an earlier version of the same table"
            continue
        query.deps[key] = target


# ---------------------------------------------------------- CTE generation
def block_reason(model, definition, use_seq):
    """Why 'definition' cannot be turned into a CTE for a statement at 'use_seq' (None = safe)."""
    if not definition.queries:
        return "it has no SELECT to convert (column definitions / VALUES only)"
    if definition.kind == "create":
        if not INLINE_CREATE_INSERT_TABLES:
            return "built with CREATE TABLE + INSERT..SELECT (INLINE_CREATE_INSERT_TABLES=False)"
        cols = [c.lower() for c in getattr(definition.queries[0], "insert_columns", [])]
        if len(definition.queries) != 1 or (cols and cols != [c.lower() for c in definition.columns]) \
                or re.search(r"\b(IDENTITY|DEFAULT)\b", definition.statement, re.I):
            return "CREATE TABLE + INSERT logic cannot be rebuilt exactly"
    query = definition.queries[0]
    if query.unsafe:
        return query.unsafe
    own = {q.seq for q in definition.queries}
    for key in [definition.key] + [n.lower() for n, _ in query.refs]:
        if any(definition.seq <= m < use_seq and m not in own and m != definition.seq
               for m in model.mods.get(key, [])):
            return "'%s' is changed or dropped between its creation and this use" % key
    for var in query.variables:
        if any(definition.seq < m < use_seq for m in model.var_sets.get(var, [])):
            return "variable @%s is reassigned before this use" % var
    return None


def required_ctes(model, definition, query):
    selected = {}

    def walk(current):
        for key, dep in current.items():
            if not ENABLE_RECURSIVE_CTE or selected.get(key) is dep:
                continue
            if not dep.deps and not INLINE_ROOT_TABLES:
                continue
            reason = "two different versions are needed" if key in selected else block_reason(model, dep, query.seq)
            if key == definition.key or key in model.cyclic or definition.key in model.cyclic:
                reason = "it is part of (or depends on) a circular dependency"
            if reason:
                log.warning("'%s': '%s' kept as a table reference because %s.", definition.name, dep.name, reason)
                continue
            selected[key] = dep
            walk(dep.deps)

    walk(query.deps)
    return sorted(selected.values(), key=lambda x: x.seq)


def rename_refs(model, fragment, renames):
    """Point table references / column qualifiers at CTE names. renames: key -> (new, schemas)."""
    if not renames:
        return fragment.text
    toks, edits, i = tokenize(fragment.masked), [], 0
    name_like = lambda j: j < len(toks) and (toks[j].token_type.name == "IDENTIFIER"
                                             or re.match(r"[^\W\d]", toks[j].text))
    while i < len(toks):
        if not name_like(i):
            i += 1
            continue
        chain = [i]
        while at(toks, chain[-1] + 1) in (".", "..") and name_like(chain[-1] + 2):
            chain.append(chain[-1] + 2)
        for pos, j in enumerate(chain):
            name = clean_name(model.source, toks[j])
            if name.lower() not in renames:
                continue
            new, schemas = renames[name.lower()]
            qualifiers = [clean_name(model.source, toks[k]).lower() for k in chain[:pos]]
            if not name.startswith("#"):
                last, before_column = pos == len(chain) - 1, pos == len(chain) - 2
                table_position = last and at(toks, chain[0] - 1) in ("FROM", "JOIN", "APPLY", ",")
                if any(q not in schemas for q in qualifiers) or not (table_position or before_column):
                    continue
            if new.lower() == name.lstrip("#").lower():
                if pos == 0 and not name.startswith("#"):
                    continue  # already correct: keep the author's casing
                new = name.lstrip("#")
            if toks[j].token_type.name == "IDENTIFIER":
                new = "[%s]" % new
            edits.append((toks[chain[0]].start, toks[j].end + 1, new))
            break
        i = chain[-1] + 1
    text = fragment.text
    for start, end, new in reversed(edits):
        text = text[:start] + new + text[end:]
    return text


def render_query(model, definition, query):
    selected = required_ctes(model, definition, query)
    if not selected:  # nothing to add: return the original statement
        parts = []
        if query.ctes:
            listed = ",\n".join("%s%s AS\n(\n%s\n)" % (n, c, indent(b.text)) for n, c, b in query.ctes)
            parts.append("WITH " + listed)
        parts.append(tidy(query.main.text)[0])
        sql = "\n".join(parts)
        return terminate(query.head.text.strip() + "\n" + sql if query.head else sql)

    reserved = {n.lower() for n, _, _ in query.ctes} | {w.lower() for w in RESERVED}
    for q in [query] + [d.queries[0] for d in selected]:
        reserved |= {n.lower() for n, s in q.refs if n.lower() not in {d.key for d in selected}}

    def unique(base):
        candidate, n = base, 1
        while candidate.lower() in reserved:
            candidate, n = "cte_%s%s" % (base, "" if n == 1 else n), n + 1
        reserved.add(candidate.lower())
        return candidate

    renames, entries = {}, []
    for dep in selected:
        schemas = model.temp_schemas | {dep.schema.lower(), "", "dbo"}
        new = unique(dep.name.lstrip("#"))
        dep_query = dep.queries[0]
        scope = dict(renames)
        for inner_name, columns, body in dep_query.ctes:  # hoist the upstream query's own CTEs
            inner_new = unique(inner_name)
            entries.append((inner_new, columns, rename_refs(model, body, scope)))
            scope[inner_name.lower()] = (inner_new, {""})
        columns = " (%s)" % ", ".join(definition_columns(dep)) if dep.kind == "create" else ""
        entries.append((new, columns, rename_refs(model, dep_query.body, scope)))
        renames[dep.key] = (new, schemas)

    own = [(n, c, rename_refs(model, b, renames)) for n, c, b in query.ctes]
    scope = {k: v for k, v in renames.items() if k not in {n.lower() for n, _, _ in query.ctes}}
    main = tidy(rename_refs(model, query.main, scope))[0]
    with_clause = "WITH " + ",\n".join("%s%s AS\n(\n%s\n)" % (n, c, indent(b)) for n, c, b in entries + own)
    head = query.head.text.strip() + "\n" if query.head else ""
    return terminate(head + with_clause + "\n" + main)


def definition_columns(definition):
    return definition.columns


def indent(text):
    body, safe = tidy(text)
    return textwrap.indent(body, "    ") if safe else body


def definition_logic(model, definition):
    pieces = list(definition.drops) if INCLUDE_DROP_STATEMENTS else []
    if definition.kind == "create":
        pieces.append(definition.statement)
    for query in definition.queries:
        try:
            pieces.append(render_query(model, definition, query))
        except Exception as error:
            log.error("'%s': CTE generation failed (%s); original SQL kept.", definition.name, error)
            original = query.main.text
            pieces.append(terminate(query.head.text + "\n" + original if query.head else original))
    return "\n\n".join(pieces + definition.cleanup)


# ---------------------------------------------------------- dependency graph
def dependency_graph(model):
    """Same dependency edges that drive CTE generation."""
    order = list(model.versions)
    position = {k: i for i, k in enumerate(order)}
    graph = {}
    for key in order:
        ups = set()
        for definition in model.versions[key]:
            ups |= set(definition.deps)
        graph[key] = sorted((u for u in ups if u in position), key=position.get)
    # levels by topological order (longest path from an independent table); leftovers are cyclic
    waiting = {k: len(v) for k, v in graph.items()}
    children = {k: [] for k in graph}
    for key, ups in graph.items():
        for up in ups:
            children[up].append(key)
    model.level = {k: 0 for k, n in waiting.items() if n == 0}
    queue = list(model.level)
    for key in queue:  # the list grows while iterating
        for child in children[key]:
            waiting[child] -= 1
            if waiting[child] == 0:
                model.level[child] = 1 + max(model.level[u] for u in graph[child])
                queue.append(child)
    model.cyclic = {k for k in graph if k not in model.level}
    return graph


def display_names(model):
    """pre_table label per table: its query name when it has one (unique), else the table name."""
    names, used = {}, set()
    for key, definitions in model.versions.items():
        label = definitions[0].name
        found = next((d.query_name for d in definitions if d.query_name), None)
        if USE_QUERY_NAME_AS_PRE_TABLE and found and found.lower() not in used:
            label = found
        names[key] = label
        used.add(label.lower())
    return names


def graph_rows(model, graph, names):
    level = model.level

    rows, total = [], 0
    for key in graph:
        if key not in level:
            involved = ", ".join(names[k] for k in graph if k not in level)
            log.error("Circular dependency affects '%s' (tables involved or downstream: %s)", names[key], involved)
            rows.append((names[key], None, "CIRCULAR DEPENDENCY (cycle or downstream of one): " + involved))
            continue
        paths, stack, truncated = [], [(key,)], False
        while stack:
            path = stack.pop()
            ups = graph[path[0]]
            if not INCLUDE_ALL_DEPENDENCY_PATHS and ups:
                ups = [max(ups, key=level.get)]
            if ups:
                stack.extend((u,) + path for u in reversed(ups))
            elif len(paths) >= MAX_DEPENDENCY_PATHS:
                truncated = True
                break
            else:
                paths.append(" -> ".join(names[k] for k in path))
        total += len(paths)
        cell = "; ".join(paths)
        if truncated:
            cell += "; [INCOMPLETE: MAX_DEPENDENCY_PATHS reached]"
            log.warning("Dependency paths of '%s' truncated at %d.", names[key], MAX_DEPENDENCY_PATHS)
        if model.unresolved.get(key):
            cell += " [UNRESOLVED: %s]" % ", ".join(sorted(model.unresolved[key]))
        rows.append((names[key], level[key], cell))
    log.info("Dependency paths: %d, maximum depth: %d", total, max(level.values(), default=0))
    return rows


# ---------------------------------------------------------- transformation, I/O, export
def apply_text_rules(sql):
    flags = 0 if CASE_SENSITIVE_MATCHING else re.IGNORECASE
    for word in REMOVE_WORDS_LIST:
        if word:
            sql, n = re.subn(re.escape(word), "", sql, flags=flags)
            if n:
                log.debug("Removed '%s' %d time(s)", word, n)
    if REPLACEMENT_DICT:
        keys = sorted((k for k in REPLACEMENT_DICT if k), key=len, reverse=True)
        lookup = {(k if CASE_SENSITIVE_MATCHING else k.lower()): v for k, v in REPLACEMENT_DICT.items()}

        def pattern(k):
            p = re.escape(k)
            if WHOLE_WORD_REPLACEMENT:
                p = (r"(?<!\w)" if re.match(r"\w", k) else "") + p + (r"(?!\w)" if re.search(r"\w$", k) else "")
            return p

        if keys:  # single pass, so one replacement never feeds another
            sql, n = re.subn("|".join(map(pattern, keys)),
                             lambda m: lookup[m.group(0) if CASE_SENSITIVE_MATCHING else m.group(0).lower()],
                             sql, flags=flags)
            if n:
                log.debug("Replacements made: %d", n)
    return sql


def local_path(path):
    return "/dbfs/" + path[len("dbfs:/"):].lstrip("/") if path.startswith("dbfs:/") else path


def read_sql(path):
    path = local_path(path)
    if not os.path.isfile(path):
        raise FileNotFoundError("Input SQL file not found: %s" % path)
    with open(path, "rb") as handle:
        raw = handle.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encoding = "utf-16"
    else:
        encoding = "utf-8-sig" if INPUT_ENCODING.lower().replace("-", "") == "utf8" else INPUT_ENCODING
    text = raw.decode(encoding).replace("\r\n", "\n")
    log.info("Loaded %s (%d characters)", path, len(text))
    return text


def save_file(path, writer):
    """Write locally, then copy: /dbfs does not support the random writes xlsx needs."""
    path = local_path(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        temp = os.path.join(folder, os.path.basename(path))
        writer(temp)
        shutil.copyfile(temp, path)


def write_excel(path, sheets):
    book = Workbook()
    book.remove(book.active)
    for title, headers, rows, widths in sheets:
        sheet = book.create_sheet(title)
        sheet.append(headers)
        for row in rows:
            long_col = len(headers) - 1
            value = ILLEGAL_CHARACTERS_RE.sub("", row[long_col])
            chunks = [value[i:i + 32000] for i in range(0, len(value), 32000)] or [""]
            if len(chunks) > 1:
                log.warning("%s / %s exceeds Excel's cell limit; split over %d rows.", title, row[0], len(chunks))
            for n, chunk in enumerate(chunks):
                first = row[0] if n == 0 else "%s (part %d)" % (row[0], n + 1)
                sheet.append([first] + list(row[1:long_col]) + [chunk])
                for cell in sheet[sheet.max_row]:
                    if isinstance(cell.value, str):
                        cell.data_type = "s"  # never interpret SQL as a formula
        if ENABLE_EXCEL_FORMATTING:
            for cells in sheet.iter_rows():
                for cell in cells:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                    cell.font = Font(name="Arial", size=10)
            for cell in sheet[1]:
                cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1F4E78")
            for letter, width in zip("ABC", widths):
                sheet.column_dimensions[letter].width = width
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
    save_file(path, book.save)
    log.info("Excel written: %s", local_path(path))


def setup_logging():
    buffer = io.StringIO()
    log.handlers.clear()
    log.propagate = False
    log.setLevel(LOG_LEVEL)
    for handler in (logging.StreamHandler(), logging.StreamHandler(buffer)):
        handler.setFormatter(logging.Formatter("%(levelname)s | %(message)s"))
        log.addHandler(handler)
    return buffer


def run():
    buffer = setup_logging()
    try:
        source = Source(read_sql(INPUT_SQL_PATH))
        model = build_model(source)
        graph = dependency_graph(model)
        used = {u for ups in graph.values() for u in ups}
        log.info("Temp tables: %d (independent %d, dependent %d)", len(graph),
                 sum(not v for v in graph.values()), sum(bool(v) for v in graph.values()))

        names = display_names(model)
        entries = []
        for key, definitions in model.versions.items():
            if EXTRACT_INTERMEDIATE_TABLES or key not in used:
                logic = "\n\n".join(definition_logic(model, d) for d in definitions)
                entries.append((definitions[0].seq, names[key], logic))
        for seq, pseudo in model.standalone:
            entries.append((seq, pseudo.name, definition_logic(model, pseudo)))
        tables = [(label, apply_text_rules(logic)) for _, label, logic in sorted(entries, key=lambda e: e[0])]
        inserts = [(name, apply_text_rules(sql)) for name, sql in model.inserts]
        paths = graph_rows(model, graph, names) if GENERATE_DEPENDENCY_GRAPH else []
        log.info("INSERT..VALUES statements: %d", len(inserts))

        write_excel(OUTPUT_EXCEL_PATH, [
            ("Temp_Tables", ["pre_table", "logic"], tables, (32, 110)),
            ("Insert_Statements", ["pre_table", "logic"], inserts, (32, 110)),
            ("Dependency_Graph", ["pre_table", "dependency_level", "dependency_graph"], paths, (32, 20, 100)),
        ])
        return {"tables": tables, "inserts": inserts, "graph": paths}
    except Exception:
        log.exception("Extraction failed")
        raise
    finally:
        if LOG_FILE_PATH:
            try:
                def dump(p):
                    with open(p, "w", encoding="utf-8") as handle:
                        handle.write(buffer.getvalue())
                save_file(LOG_FILE_PATH, dump)
            except OSError as error:
                log.warning("Could not write log file: %s", error)


if __name__ == "__main__":
    run()