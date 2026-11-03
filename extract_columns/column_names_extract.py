
"""
Extract table names from Azure SQL (T-SQL) logic stored in an Excel sheet.

INPUT:
    Excel columns:
    rule_name | rule_type | firebird_logic

OUTPUT:
    Excel columns:
    rule_name | firebird_logic | comments

comments:
    Comma-separated list of all tables used in the SQL query.

Supports:
    - FROM
    - INNER JOIN
    - LEFT JOIN
    - RIGHT JOIN
    - FULL JOIN
    - Subqueries
    - CTEs
    - Comma-separated joins
    - Schema-qualified table names
    - Bracketed table names
    - UPDATE / INSERT / MERGE / DELETE
    - Temporary table filtering

Requirements:
    pip install pyspark pandas openpyxl
"""

import os
import re
import sys

import pandas as pd

# ------------------------------------------------------------
# PYTHON CONFIGURATION FOR WINDOWS + PYSPARK
# ------------------------------------------------------------

PYTHON_EXE = sys.executable

os.environ["PYSPARK_PYTHON"] = PYTHON_EXE
os.environ["PYSPARK_DRIVER_PYTHON"] = PYTHON_EXE

print("Python executable:", PYTHON_EXE)


from pyspark.sql import SparkSession
from pyspark.sql.functions import udf, col
from pyspark.sql.types import StringType


# ------------------------------------------------------------
# CONFIGURATION
# ------------------------------------------------------------

INPUT_PATH = (
    r"C:\Users\dharn\OneDrive\Desktop"
    r"\crosspollination\extract_columns\rules_input.xlsx"
)

SHEET_NAME = 0

KEEP_SCHEMA = False
# True  -> dbo.Customers
# False -> Customers

STRIP_PREFIX = True
# True -> OALL_23444_Payments becomes Payments
# True -> 6960_Shipments becomes Shipments

INCLUDE_TEMP_TABLES = False
# True  -> Include #temp tables and @table variables
# False -> Exclude them


# ------------------------------------------------------------
# SQL TOKENIZER
# ------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
    \[[^\]]*\]            |
    "[^"]*"               |
    `[^`]*`               |
    [A-Za-z0-9_#@$]+      |
    [().,;]               |
    \S
    """,
    re.VERBOSE,
)


_END_FROM = {
    "WHERE", "GROUP", "ORDER", "HAVING", "UNION",
    "EXCEPT", "INTERSECT", "ON", "SET", "SELECT",
    "WINDOW", "FOR", "OPTION", "VALUES", "OUTPUT",
    "WHEN", "THEN", "CROSS", "OUTER", "APPLY",
}


_NOT_A_TABLE = {
    "SELECT", "WHERE", "ON", "AS", "SET", "VALUES",
    "WITH", "LATERAL", "OPENJSON", "OPENROWSET",
    "OPENQUERY", "STRING_SPLIT",
}


# ------------------------------------------------------------
# REMOVE SQL COMMENTS AND STRING LITERALS
# ------------------------------------------------------------

def _clean_sql(sql: str) -> str:

    out = []
    i = 0
    n = len(sql)

    while i < n:

        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # Single-line comments
        if c == "-" and nxt == "-":

            while i < n and sql[i] not in "\r\n":
                i += 1

        # Multi-line comments
        elif c == "/" and nxt == "*":

            i += 2

            while i < n - 1 and not (
                sql[i] == "*" and sql[i + 1] == "/"
            ):
                i += 1

            i = min(i + 2, n)
            out.append(" ")

        # String literals
        elif c == "'":

            i += 1

            while i < n:

                if (
                    sql[i] == "'"
                    and i + 1 < n
                    and sql[i + 1] == "'"
                ):
                    i += 2

                elif sql[i] == "'":

                    i += 1
                    break

                else:
                    i += 1

            out.append("''")

        else:

            out.append(c)
            i += 1

    return "".join(out)


# ------------------------------------------------------------
# REMOVE BRACKETS AND QUOTES
# ------------------------------------------------------------

def _strip_quotes(part: str) -> str:

    if len(part) >= 2 and (
        (part[0] == "[" and part[-1] == "]")
        or (part[0] == '"' and part[-1] == '"')
        or (part[0] == "`" and part[-1] == "`")
    ):
        return part[1:-1]

    return part


# ------------------------------------------------------------
# CLEAN TABLE NAME PREFIX
# ------------------------------------------------------------

def _clean_table_name(name: str) -> str:

    if STRIP_PREFIX:

        stripped = re.sub(
            r"^(?:[A-Za-z]+_)?(?:\d+_)+",
            "",
            name
        )

        if stripped:
            name = stripped

    return name


# ------------------------------------------------------------
# IDENTIFY CTE NAMES
# ------------------------------------------------------------

def _cte_names(cleaned: str):

    if not re.search(
        r"\bWITH\b",
        cleaned,
        re.IGNORECASE
    ):
        return set()

    pattern = re.compile(
        r"(?:\bWITH\b|,)\s*(\[?\w+\]?)\s*"
        r"(?:\([^()]*\))?\s*\bAS\s*\(",
        re.IGNORECASE,
    )

    return {
        _strip_quotes(m.group(1)).lower()
        for m in pattern.finditer(cleaned)
    }


# ------------------------------------------------------------
# EXTRACT TABLE NAMES FROM SQL
# ------------------------------------------------------------

def extract_tables(sql) -> list:

    if sql is None or (
        isinstance(sql, float) and pd.isna(sql)
    ):
        return []

    cleaned = _clean_sql(str(sql))

    tokens = _TOKEN_RE.findall(cleaned)

    ctes = _cte_names(cleaned)

    tables = []
    seen = set()

    depth = 0

    from_active = {}

    expect_table = False

    i = 0
    n = len(tokens)

    while i < n:

        t = tokens[i]
        u = t.upper()

        # Opening parenthesis
        if t == "(":

            depth += 1
            from_active[depth] = False
            expect_table = False

            i += 1
            continue

        # Closing parenthesis
        if t == ")":

            from_active.pop(depth, None)

            depth = max(depth - 1, 0)

            expect_table = False

            i += 1
            continue

        # FROM
        if u == "FROM":

            from_active[depth] = True
            expect_table = True

            i += 1
            continue

        # JOIN / INTO / UPDATE
        if u in ("JOIN", "INTO", "UPDATE"):

            expect_table = True

            i += 1
            continue

        # MERGE USING
        if u == "USING" and re.search(
            r"\bMERGE\b",
            cleaned,
            re.IGNORECASE
        ):

            expect_table = True

            i += 1
            continue

        # TRUNCATE TABLE / ALTER TABLE / DROP TABLE
        if (
            u == "TABLE"
            and i > 0
            and tokens[i - 1].upper() in (
                "TRUNCATE", "ALTER", "DROP"
            )
        ):

            expect_table = True

            i += 1
            continue

        # End of FROM clause
        if u in _END_FROM:

            from_active[depth] = False
            expect_table = False

            i += 1
            continue

        # Comma-separated joins
        if t == ",":

            if from_active.get(depth):
                expect_table = True

            i += 1
            continue

        # Extract expected table
        if expect_table:

            if u in _NOT_A_TABLE:

                expect_table = False

                i += 1
                continue

            # Read schema-qualified names
            parts = [_strip_quotes(t)]

            j = i + 1

            while (
                j + 1 < n
                and tokens[j] == "."
                and tokens[j + 1] not in "().,;"
            ):

                parts.append(
                    _strip_quotes(tokens[j + 1])
                )

                j += 2

            # Ignore table-valued functions
            is_function = (
                j < n and tokens[j] == "("
            )

            raw_table = parts[-1]

            is_temp = (
                raw_table.startswith("#")
                or raw_table.startswith("@")
            )

            if (
                not is_function
                and raw_table.lower() not in ctes
                and (
                    INCLUDE_TEMP_TABLES
                    or not is_temp
                )
            ):

                table = _clean_table_name(raw_table)

                if KEEP_SCHEMA and len(parts) > 1:

                    table = ".".join(
                        parts[:-1] + [table]
                    )

                key = table.lower()

                if key not in seen:

                    seen.add(key)
                    tables.append(table)

            expect_table = False

            i = j
            continue

        i += 1

    return tables


# ------------------------------------------------------------
# CONVERT TABLE NAMES INTO COMMENTS COLUMN
# ------------------------------------------------------------

def tables_as_comment(sql) -> str:

    return ", ".join(
        extract_tables(sql)
    )


# ------------------------------------------------------------
# MAIN SPARK PIPELINE
# ------------------------------------------------------------

def main():

    print("\nStarting Spark session...")

    spark = (
        SparkSession.builder
        .appName("ExtractTablesFromRules")
        .master("local[*]")
        .config(
            "spark.pyspark.python",
            PYTHON_EXE
        )
        .config(
            "spark.pyspark.driver.python",
            PYTHON_EXE
        )
        .config(
            "spark.sql.execution.arrow.pyspark.enabled",
            "false"
        )
        .getOrCreate()
    )

    print("Spark session started successfully.")

    try:

        # ----------------------------------------------------
        # READ EXCEL
        # ----------------------------------------------------

        print("\nReading input Excel file...")

        if not os.path.exists(INPUT_PATH):

            raise FileNotFoundError(
                f"Input Excel file not found: {INPUT_PATH}"
            )

        pdf = pd.read_excel(
            INPUT_PATH,
            sheet_name=SHEET_NAME,
            dtype=str
        )

        pdf.columns = [
            c.strip().lower()
            for c in pdf.columns
        ]

        required = {
            "rule_name",
            "rule_type",
            "firebird_logic"
        }

        missing = required - set(pdf.columns)

        if missing:

            raise ValueError(
                f"Input sheet is missing columns: {missing}"
            )

        print("Excel file loaded successfully.")

        print("Total records:", len(pdf))

        # ----------------------------------------------------
        # CREATE SPARK DATAFRAME
        # ----------------------------------------------------

        print("\nCreating Spark DataFrame...")

        sdf = spark.createDataFrame(
            pdf[
                [
                    "rule_name",
                    "rule_type",
                    "firebird_logic"
                ]
            ].fillna("")
        )

        # ----------------------------------------------------
        # EXTRACT TABLE NAMES USING UDF
        # ----------------------------------------------------

        print("\nExtracting table names...")

        tables_udf = udf(
            tables_as_comment,
            StringType()
        )

        result = (
            sdf
            .withColumn(
                "comments",
                tables_udf(col("firebird_logic"))
            )
            .select(
                "rule_name",
                "firebird_logic",
                "comments"
            )
        )

        # ----------------------------------------------------
        # GENERATE OUTPUT FILE PATH
        # ----------------------------------------------------

        out_dir = os.path.dirname(INPUT_PATH)

        base = os.path.splitext(
            os.path.basename(INPUT_PATH)
        )[0]

        output_path = os.path.join(
            out_dir,
            f"{base}_with_comments.xlsx"
        )

        # ----------------------------------------------------
        # CONVERT TO PANDAS
        # ----------------------------------------------------

        print("\nConverting Spark DataFrame to Pandas...")

        output_pdf = result.toPandas()

        # ----------------------------------------------------
        # EXPORT TO EXCEL
        # ----------------------------------------------------

        print("\nWriting output Excel file...")

        output_pdf.to_excel(
            output_path,
            index=False,
            engine="openpyxl"
        )

        print("\n======================================")
        print("SUCCESS!")
        print("======================================")

        print("Output file:", output_path)

        print(
            "Total records processed:",
            len(output_pdf)
        )

        print("======================================")

    finally:

        spark.stop()

        print("\nSpark session stopped.")


# ------------------------------------------------------------
# EXECUTION
# ------------------------------------------------------------

if __name__ == "__main__":

    main()
