"""Per-session stdio configuration for the community Lean LSP MCP server."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

NAME = 'statlean_lsp'
TOOLS = ('lean_diagnostic_messages', 'lean_goal', 'lean_term_goal', 'lean_hover_info', 'lean_multi_attempt')
# Keep online searches, project builds and verification on the workflow's existing paths.
DISABLED = ('lean_leansearch', 'lean_leanfinder', 'lean_loogle', 'lean_hammer_premise',
            'lean_build', 'lean_verify', 'lean_run_code', 'lean_profile_proof', 'lean_minimal_hypotheses',
            'lean_get_widget_source', 'lean_get_widgets', 'lean_references', 'lean_code_actions',
            'lean_declaration_file', 'lean_completions', 'lean_local_search', 'lean_file_outline')


def launcher(cfg: dict) -> tuple[str, ...]:
    if not cfg['lean_lsp']:
        return ()
    override = os.environ.get('LEAN_LSP_MCP_BIN')
    binary = shutil.which(override or 'lean-lsp-mcp')
    if binary:
        return (os.path.abspath(binary),)
    uvx = None if override else shutil.which('uvx')
    if uvx:
        return (os.path.abspath(uvx), '--from', 'lean-lsp-mcp==' + cfg['lean_lsp_version'], 'lean-lsp-mcp')
    return ()


def server(cmd, workspace):
    return dict(command=cmd[0], args=list(cmd[1:]), env={
        'LEAN_PROJECT_PATH': str(Path(workspace).resolve()),
        'LEAN_LSP_MAX_OPEN_FILES': '2',
        'LEAN_MCP_DISABLED_TOOLS': ','.join(DISABLED),
        'LEAN_MCP_INSTRUCTIONS': 'Use the current Lean project. Positions are one-based.',
    })


def codex_args(config):
    """Encode the stdio server as a TOML inline table for this codex exec only."""
    fields = dict(config, enabled_tools=TOOLS, startup_timeout_sec=90, tool_timeout_sec=180,
                  env_vars=['ELAN_HOME', 'LEAN_NUM_THREADS', 'UV_CACHE_DIR', 'UV_TOOL_DIR', 'UV_PYTHON_INSTALL_DIR', 'UV_OFFLINE'])
    env = fields.pop('env')
    values = [f'{k} = {json.dumps(v, ensure_ascii=False)}' for k, v in fields.items()]
    values.append('env = {' + ', '.join(f'{k} = {json.dumps(v, ensure_ascii=False)}' for k, v in env.items()) + '}')
    return ['-c', f'mcp_servers.{NAME}=' + '{' + ', '.join(values) + '}']
