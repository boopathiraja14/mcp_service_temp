"""
Oracle DB MCP Server
====================
A FastMCP server that connects to an Oracle database and exposes:
  - Resources: DB schema, table context, query templates, connection info
  - Tools: query execution, schema introspection, template management
  - Prompts: pre-built prompt templates for common DB tasks

Requirements:
    pip install fastmcp oracledb python-dotenv

Usage:
    python oracle_mcp_server.py
    # or run as MCP server:
    fastmcp run oracle_mcp_server.py
"""

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import oracledb
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.resources import Resource

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DB_CONFIG = {
    "user": os.getenv("ORACLE_USER", "system"),
    "password": os.getenv("ORACLE_PASSWORD", ""),
    "dsn": os.getenv("ORACLE_DSN", "localhost:1521/XEPDB1"),
    # Optional: wallet dir for mTLS / Autonomous DB
    "wallet_location": os.getenv("ORACLE_WALLET_LOCATION", ""),
    "wallet_password": os.getenv("ORACLE_WALLET_PASSWORD", ""),
}

# In-memory store for user-defined context notes per table
_table_context_store: dict[str, str] = {}

# In-memory template store: name -> SQL template string
_query_templates: dict[str, dict[str, str]] = {}


# ---------------------------------------------------------------------------
# DB connection helpers
# ---------------------------------------------------------------------------

def _get_connection() -> oracledb.Connection:
    """Return a new Oracle connection. Supports thick/thin mode and wallets."""
    kwargs: dict[str, Any] = {
        "user": DB_CONFIG["user"],
        "password": DB_CONFIG["password"],
        "dsn": DB_CONFIG["dsn"],
    }
    if DB_CONFIG["wallet_location"]:
        kwargs["wallet_location"] = DB_CONFIG["wallet_location"]
        kwargs["wallet_password"] = DB_CONFIG["wallet_password"]
    return oracledb.connect(**kwargs)


def _query(sql: str, params: dict | None = None) -> list[dict]:
    """Execute a SELECT and return rows as list-of-dicts."""
    with _get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or {})
            cols = [d[0].lower() for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]


def _execute(sql: str, params: dict | None = None) -> int:
    """Execute a DML statement and return rowcount."""
    with _get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or {})
            conn.commit()
            return cur.rowcount


# ---------------------------------------------------------------------------
# FastMCP app
# ---------------------------------------------------------------------------

mcp = FastMCP(
    name="oracle-db-mcp",
    description="MCP server for Oracle Database — schema, context, and query tools",
)


# ===========================================================================
# RESOURCES
# ===========================================================================

@mcp.resource("oracle://connection/info")
def resource_connection_info() -> str:
    """Basic connection metadata (no credentials)."""
    return json.dumps(
        {
            "dsn": DB_CONFIG["dsn"],
            "user": DB_CONFIG["user"],
            "driver": "python-oracledb",
            "server_time": datetime.utcnow().isoformat() + "Z",
        },
        indent=2,
    )


@mcp.resource("oracle://schema/tables")
def resource_all_tables() -> str:
    """List all user-accessible tables with row counts."""
    rows = _query(
        """
        SELECT t.table_name,
               t.num_rows,
               t.last_analyzed,
               c.comments AS table_comment
        FROM   user_tables t
        LEFT JOIN user_tab_comments c ON c.table_name = t.table_name
        ORDER BY t.table_name
        """
    )
    return json.dumps(rows, indent=2, default=str)


@mcp.resource("oracle://schema/table/{table_name}")
def resource_table_schema(table_name: str) -> str:
    """
    Full schema for a single table: columns, data types, constraints,
    indexes, and any stored context notes.
    """
    table_upper = table_name.upper()

    columns = _query(
        """
        SELECT c.column_name,
               c.data_type,
               c.data_length,
               c.data_precision,
               c.data_scale,
               c.nullable,
               c.data_default,
               cc.comments AS column_comment
        FROM   user_tab_columns c
        LEFT JOIN user_col_comments cc
               ON cc.table_name  = c.table_name
              AND cc.column_name = c.column_name
        WHERE  c.table_name = :tname
        ORDER BY c.column_id
        """,
        {"tname": table_upper},
    )

    constraints = _query(
        """
        SELECT uc.constraint_name,
               uc.constraint_type,
               ucc.column_name,
               uc.r_constraint_name,
               uc.status
        FROM   user_constraints uc
        JOIN   user_cons_columns ucc
               ON ucc.constraint_name = uc.constraint_name
        WHERE  uc.table_name = :tname
        ORDER BY uc.constraint_type, ucc.position
        """,
        {"tname": table_upper},
    )

    indexes = _query(
        """
        SELECT ui.index_name,
               ui.index_type,
               ui.uniqueness,
               uic.column_name,
               uic.column_position
        FROM   user_indexes ui
        JOIN   user_ind_columns uic ON uic.index_name = ui.index_name
        WHERE  ui.table_name = :tname
        ORDER BY ui.index_name, uic.column_position
        """,
        {"tname": table_upper},
    )

    result = {
        "table_name": table_upper,
        "columns": columns,
        "constraints": constraints,
        "indexes": indexes,
        "context_notes": _table_context_store.get(table_upper, ""),
    }
    return json.dumps(result, indent=2, default=str)


@mcp.resource("oracle://schema/views")
def resource_views() -> str:
    """List all user views with their DDL text."""
    rows = _query(
        """
        SELECT view_name, text_length, text
        FROM   user_views
        ORDER BY view_name
        """
    )
    return json.dumps(rows, indent=2, default=str)


@mcp.resource("oracle://schema/procedures")
def resource_procedures() -> str:
    """List all stored procedures and functions."""
    rows = _query(
        """
        SELECT object_name, object_type, status, last_ddl_time
        FROM   user_objects
        WHERE  object_type IN ('PROCEDURE', 'FUNCTION', 'PACKAGE')
        ORDER BY object_type, object_name
        """
    )
    return json.dumps(rows, indent=2, default=str)


@mcp.resource("oracle://context/tables")
def resource_table_context_all() -> str:
    """All stored human-readable context notes for tables."""
    return json.dumps(_table_context_store, indent=2)


@mcp.resource("oracle://templates")
def resource_all_templates() -> str:
    """All saved SQL query templates."""
    return json.dumps(_query_templates, indent=2)


@mcp.resource("oracle://templates/{template_name}")
def resource_template(template_name: str) -> str:
    """A specific SQL query template by name."""
    tpl = _query_templates.get(template_name)
    if not tpl:
        return json.dumps({"error": f"Template '{template_name}' not found"})
    return json.dumps(tpl, indent=2)


# ===========================================================================
# TOOLS
# ===========================================================================

@mcp.tool()
def run_query(sql: str, params: dict | None = None) -> str:
    """
    Execute a SELECT query against Oracle and return results as JSON.

    Args:
        sql:    A SELECT statement. Parameterised with :name placeholders.
        params: Optional dict of bind variables, e.g. {"dept_id": 10}.
    """
    try:
        rows = _query(sql, params)
        return json.dumps({"rows": rows, "count": len(rows)}, indent=2, default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


@mcp.tool()
def execute_dml(sql: str, params: dict | None = None) -> str:
    """
    Execute an INSERT / UPDATE / DELETE statement.

    Args:
        sql:    DML statement with :name placeholders.
        params: Bind variables dict.

    Returns JSON with rowcount or error.
    """
    try:
        rowcount = _execute(sql, params)
        return json.dumps({"rowcount": rowcount, "status": "ok"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


@mcp.tool()
def describe_table(table_name: str) -> str:
    """
    Return column definitions for a table (quick version of the schema resource).

    Args:
        table_name: Table name (case-insensitive).
    """
    try:
        cols = _query(
            """
            SELECT column_name, data_type, data_length,
                   data_precision, data_scale, nullable
            FROM   user_tab_columns
            WHERE  table_name = :t
            ORDER BY column_id
            """,
            {"t": table_name.upper()},
        )
        return json.dumps(cols, indent=2, default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


@mcp.tool()
def set_table_context(table_name: str, context: str) -> str:
    """
    Store a human-readable description / context note for a table.
    This note is included in the oracle://schema/table/{table_name} resource.

    Args:
        table_name: Target table name.
        context:    Free-text description, business rules, notes, etc.
    """
    _table_context_store[table_name.upper()] = context
    return json.dumps({"status": "saved", "table": table_name.upper()})


@mcp.tool()
def get_table_context(table_name: str) -> str:
    """
    Retrieve the stored context note for a table.

    Args:
        table_name: Table name.
    """
    note = _table_context_store.get(table_name.upper(), "")
    return json.dumps({"table": table_name.upper(), "context": note})


@mcp.tool()
def save_template(
    name: str,
    sql: str,
    description: str = "",
    tags: list[str] | None = None,
) -> str:
    """
    Save a named SQL query template for later reuse.

    Args:
        name:        Unique template name (e.g. "monthly_sales").
        sql:         SQL with optional :param placeholders.
        description: Human-readable description.
        tags:        Optional list of category tags.
    """
    _query_templates[name] = {
        "name": name,
        "sql": sql,
        "description": description,
        "tags": tags or [],
        "created_at": datetime.utcnow().isoformat() + "Z",
    }
    return json.dumps({"status": "saved", "name": name})


@mcp.tool()
def run_template(name: str, params: dict | None = None) -> str:
    """
    Execute a saved SQL template by name.

    Args:
        name:   Template name as saved by save_template().
        params: Bind variables to fill :placeholders in the template SQL.
    """
    tpl = _query_templates.get(name)
    if not tpl:
        return json.dumps({"error": f"Template '{name}' not found"})
    try:
        rows = _query(tpl["sql"], params)
        return json.dumps(
            {"template": name, "rows": rows, "count": len(rows)},
            indent=2,
            default=str,
        )
    except Exception as exc:
        return json.dumps({"error": str(exc)})


@mcp.tool()
def delete_template(name: str) -> str:
    """
    Delete a saved SQL template.

    Args:
        name: Template name to delete.
    """
    removed = _query_templates.pop(name, None)
    if removed:
        return json.dumps({"status": "deleted", "name": name})
    return json.dumps({"status": "not_found", "name": name})


@mcp.tool()
def list_templates(tag: str | None = None) -> str:
    """
    List all saved templates, optionally filtered by tag.

    Args:
        tag: Optional tag to filter by.
    """
    templates = list(_query_templates.values())
    if tag:
        templates = [t for t in templates if tag in t.get("tags", [])]
    # Return summary (omit full SQL for brevity)
    summary = [
        {k: v for k, v in t.items() if k != "sql"}
        for t in templates
    ]
    return json.dumps(summary, indent=2)


@mcp.tool()
def get_db_stats() -> str:
    """
    Return high-level Oracle DB statistics: table count, total estimated rows,
    tablespace usage.
    """
    try:
        table_stats = _query(
            "SELECT COUNT(*) AS table_count, SUM(num_rows) AS total_rows FROM user_tables"
        )
        ts_stats = _query(
            """
            SELECT tablespace_name,
                   ROUND(SUM(bytes) / 1048576, 2) AS size_mb
            FROM   user_segments
            GROUP BY tablespace_name
            ORDER BY size_mb DESC
            """
        )
        return json.dumps(
            {"table_stats": table_stats, "tablespace_usage_mb": ts_stats},
            indent=2,
            default=str,
        )
    except Exception as exc:
        return json.dumps({"error": str(exc)})


@mcp.tool()
def search_columns(column_pattern: str) -> str:
    """
    Find all tables that have a column matching a LIKE pattern.

    Args:
        column_pattern: SQL LIKE pattern, e.g. "%CUSTOMER%" or "ID".
    """
    try:
        rows = _query(
            """
            SELECT table_name, column_name, data_type
            FROM   user_tab_columns
            WHERE  column_name LIKE :pat
            ORDER BY table_name, column_name
            """,
            {"pat": column_pattern.upper()},
        )
        return json.dumps(rows, indent=2)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# ===========================================================================
# PROMPTS
# ===========================================================================

@mcp.prompt()
def prompt_schema_summary(table_name: str) -> str:
    """
    Generate a prompt asking the LLM to summarise a table's purpose
    based on its schema resource.
    """
    return (
        f"Using the schema resource at oracle://schema/table/{table_name}, "
        f"write a concise, plain-English summary of the '{table_name}' table: "
        "what data it holds, its key columns, relationships implied by foreign keys, "
        "and any indexes worth noting."
    )


@mcp.prompt()
def prompt_generate_query(
    table_name: str,
    task_description: str,
) -> str:
    """
    Ask the LLM to write a SQL query for a described task.

    Args:
        table_name:       Primary table to query.
        task_description: Plain-English description of what the query should do.
    """
    return (
        f"Using the Oracle schema at oracle://schema/table/{table_name}, "
        f"write an efficient Oracle SQL query to: {task_description}. "
        "Use bind variables (:param_name) for any user-supplied values. "
        "Include a brief comment block explaining the query logic."
    )


@mcp.prompt()
def prompt_add_context(table_name: str) -> str:
    """Ask the LLM to suggest context notes for a table based on its schema."""
    return (
        f"Review the schema at oracle://schema/table/{table_name}. "
        "Suggest a context note (2–4 sentences) that describes this table's "
        "business purpose, key relationships, and any important data quality rules. "
        "Return only the context text, ready to be stored with set_table_context."
    )


@mcp.prompt()
def prompt_create_template(
    task_description: str,
    relevant_tables: str,
) -> str:
    """
    Ask the LLM to create a reusable SQL template for a task.

    Args:
        task_description: What the template should accomplish.
        relevant_tables:  Comma-separated list of relevant table names.
    """
    tables = [t.strip() for t in relevant_tables.split(",")]
    schema_refs = " ".join(f"oracle://schema/table/{t}" for t in tables)
    return (
        f"Using the schemas at {schema_refs}, create a reusable Oracle SQL template for: "
        f"{task_description}. "
        "Use :param_name placeholders for all variable values. "
        "Return a JSON object with keys: name (snake_case), sql, description, tags (list)."
    )


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    mcp.run()
