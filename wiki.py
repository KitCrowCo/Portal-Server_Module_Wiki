# /modules/wiki/wiki.py
"""Wiki - Markdown knowledge base and linked web view over Common Drive (data/_common/) and each user's Personal Drive (data/_users/<user>/).
Plain paths resolve inside data/_common/ (keeping all existing links, tags, access rules, and public_wiki.py intact).
Paths prefixed with '@mine/' (or '@mine') resolve strictly inside the logged-in user's data/_users/<username>/ folder, where that user always has read/write sovereignty and files are never exposed publicly."""
import re, json, shutil, os, pathlib, uuid, asyncio
from pathlib import Path
from typing import List
import urllib.parse
from datetime import datetime
from fastapi import APIRouter, Request, HTTPException, Form, Query, File, UploadFile
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse
import graphviz
from functools import lru_cache

MODULE_META = {"label": "Wiki", "icon": "&#x2139;", "description": "Markdown knowledge base over Common and Personal drives"}

router = APIRouter()
_P = "/module/wiki"
DATA_DIR = Path("./data/wiki")
WIKI_ROOT = Path(os.path.join(os.getcwd(), "data", "_common"))
USERS_ROOT = Path(os.path.join(os.getcwd(), "data", "_users"))
MINE_PRE = "@mine"
MAX_UPLOAD_BYTES = int(os.getenv("UPLOAD_LIMIT", 4096 * 1024 * 1024))

ENV = {}
IM = None
TM = None
SM = None
DE = None
BI = None
UI = None
FM = None

# --- Space & Path helpers (Common vs Personal Drive) ---

def _username(request: Request) -> str:
    u = getattr(getattr(request, "state", None), "user", None)
    return re.sub(r"[^A-Za-z0-9._-]", "", str(getattr(u, "username", "") or ""))

def _user_root(request: Request) -> Path:
    u = _username(request)
    if not u or u in (".", ".."): raise HTTPException(status_code=403, detail="Authenticated user required for Personal Drive")
    p = (USERS_ROOT / u).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p

def _is_mine(rel_path: str) -> bool:
    s = str(rel_path or "").replace("\\", "/").lstrip("/")
    return s == MINE_PRE or s.startswith(MINE_PRE + "/")

def _split_space(rel_path: str) -> tuple:
    """Returns ('mine'|'common', inner_rel_path)."""
    s = str(rel_path or "").replace("\\", "/").lstrip("/")
    if s == MINE_PRE: return "mine", ""
    if s.startswith(MINE_PRE + "/"): return "mine", s[len(MINE_PRE) + 1:].lstrip("/")
    if s.startswith("data/_common/"): s = s[len("data/_common/"):]
    return "common", s

def _join_space(space: str, inner: str) -> str:
    clean = str(inner or "").replace("\\", "/").lstrip("/")
    if space == "mine": return f"{MINE_PRE}/{clean}" if clean else MINE_PRE
    return clean

_FAST_SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".thumbs", ".fms_trash", ".muninn", ".trash", ".venv", "venv"})

def _fm_for(request: Request, space: str):
    return BI.FileManager(_user_root(request)) if space == "mine" else FM

def _notify_core(paths: list, event_type: str = "modified"):
    """Immediately notifies Core's file_server.py registry so UI.tree stays live without waiting on watchdog."""
    try:
        from core_files.file_server import notify_manual_mutation
        notify_manual_mutation([str(Path(p).resolve().as_posix()) for p in paths], event_type)
    except Exception:
        pass

def _list_dirs_fast(root: Path, max_depth: int = 4, limit: int = 300) -> list:
    """Fast, bounded directory scan (runs in a worker thread) so Move/New modals never block the event loop."""
    base = root.resolve()
    if not base.is_dir(): return []
    out = []
    def walk(cur: Path, depth: int):
        if depth > max_depth or len(out) >= limit: return
        try: entries = sorted(cur.iterdir(), key=lambda x: x.name.lower())
        except OSError: return
        for p in entries:
            if len(out) >= limit: break
            if p.name.startswith(".") or p.name in _FAST_SKIP_DIRS: continue
            try:
                if not p.is_dir() or p.is_symlink(): continue
            except OSError: continue
            out.append(p.relative_to(base).as_posix())
            walk(p, depth + 1)
    walk(base, 1)
    return out

def _dir_select_html(dirs: list, elem_id: str, name: str = "parent", cur: str = "", hidden: bool = False) -> str:
    opts = ['<option value="">(root)</option>'] + [f'<option value="{UI.escape(d)}"{" selected" if d == cur else ""}>{UI.escape(d)}</option>' for d in dirs]
    st = "width:100%;display:none" if hidden else "width:100%"
    dis = " disabled" if hidden else ""
    return f'<select id="{elem_id}" name="{name}" class="module-select" style="{st}"{dis}>{"".join(opts)}</select>'

def resolve_path(rel_path: str, request: Request = None) -> pathlib.Path:
    space, inner = _split_space(rel_path)
    if space == "mine":
        if request is None: raise HTTPException(status_code=403, detail="User context required for Personal Drive")
        base = _user_root(request)
        if inner in ("", "."): return base
        p = (base / inner).resolve()
        if p != base and base not in p.parents: raise HTTPException(status_code=400, detail="Path outside user directory")
        return p
    base = WIKI_ROOT.resolve()
    if inner in (None, "", "."): return base
    p_in = pathlib.Path(inner)
    p = p_in.resolve() if str(p_in).startswith(str(base)) else (base / inner).resolve()
    if p != base and base not in p.parents: raise HTTPException(status_code=400, detail="Path outside WIKI_ROOT")
    return p

def _resolve_relative(target: str, base_dir: str) -> str:
    return os.path.normpath(f"{base_dir}/{target}" if base_dir else target).replace("\\", "/").lstrip("/")

def display_name(name_or_path: str) -> str:
    """Hides the .md extension for display; any other extension is shown as-is."""
    p = Path(name_or_path)
    return p.stem if p.suffix.lower() == ".md" else p.name

def _tag_key(rel_path: str, request: Request = None) -> str:
    space, inner = _split_space(rel_path)
    if space == "mine" and request is not None: return f"@user:{_username(request)}/{inner}"
    return inner

def _wiki_link(m: re.Match, base_dir: str = "", space: str = "common", request: Request = None) -> str:
    """[[path/page]] or [[path/page|Display]]. Inside @mine, links resolve in @mine first unless prefixed with 'common:'."""
    target, _, alias = m.group(1).partition("|")
    target, alias = target.strip(), alias.strip()
    t_space = space
    if target.lower().startswith("common:"):
        t_space, target = "common", target[7:].lstrip("/")
    elif target.lower().startswith("mine:"):
        t_space, target = "mine", target[5:].lstrip("/")
    elif target.startswith("./") or target.startswith("../"):
        target = _resolve_relative(target, base_dir)
    has_ext = bool(Path(target).suffix)
    inner_path = target if has_ext else f"{target}.md"
    full_path = _join_space(t_space, inner_path)
    display = alias or Path(target).name
    vals = json.dumps({"type": "wiki_nav_link", "path": full_path, "label": display, "id": f"wiki-{re.sub('[^a-z0-9]', '-', full_path.lower())[:24]}"})
    try: exists = resolve_path(full_path, request).exists()
    except Exception: exists = False
    col = "var(--accent)" if exists else "#ffaa44"
    return f"""<a class="wiki-link" href="#" hx-post="/im/in" hx-vals='{UI.escape(vals)}' hx-target="body" hx-swap="none" onclick="event.preventDefault()" style="color:{col};border-bottom:var(--border-thick) dotted {col};text-decoration:none" title="{UI.escape(full_path)}">{UI.escape(display)}</a>"""

def _wiki_embed(m: re.Match, base_dir: str = "", space: str = "common") -> str:
    """![[file]] embed. './'/'../' resolve relative to the current document's folder within the active space."""
    target = m.group(1).strip()
    t_space = space
    if target.lower().startswith("common:"):
        t_space, target = "common", target[7:].lstrip("/")
    elif target.lower().startswith("mine:"):
        t_space, target = "mine", target[5:].lstrip("/")
    elif target.startswith("./") or target.startswith("../"):
        target = _resolve_relative(target, base_dir)
    full_path = _join_space(t_space, target)
    ext = Path(target).suffix.lower()
    url = f"{_P}/raw/{urllib.parse.quote(full_path, safe='/')}"
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"): return f'<img src="{url}" alt="{UI.escape(target)}" style="max-width:100%;border-radius:var(--radius);">'
    if ext in (".mp4", ".webm", ".ogg"): return f'<video src="{url}" controls style="max-width:100%;border-radius:var(--radius);"></video>'
    if ext == ".pdf": return f'<iframe src="{url}" style="width:100%;height:32rem;border:var(--border-thick) solid var(--border);border-radius:var(--radius);"></iframe>'
    return f'<a href="{url}" style="color:var(--accent)">&#x1F4CE; {UI.escape(target)}</a>'

def _space_bar_html(space: str, username: str) -> str:
    btn = lambda sp, lbl, title: f"""<button type="button" class="ui-btn" style="flex:1;padding:.2rem .35rem;font-size:.72rem;{"background:var(--accent_dim);border-color:var(--accent);color:var(--accent)" if space == sp else "opacity:.78"}" hx-post="/im/in" hx-vals='{json.dumps({"type": "wiki_switch_space", "space": sp, "lvl": 1})}' hx-target="body" hx-swap="none" title="{UI.escape(title)}">{lbl}</button>"""
    return f"""<div style="display:flex;gap:.25rem;padding:.25rem .35rem;border-bottom:var(--border-thick) solid var(--border);background:var(--bg_panel);flex-shrink:0">{btn("common", "Common", "Shared group drive (data/_common/)")}{btn("mine", f"My Files ({UI.escape(username)})", f"Personal drive (data/_users/{UI.escape(username)}/)")}</div>"""

def _wiki_tree_html(request: Request, active_path: str = "", space: str = "common") -> str:
    wiki_only = (SM.get("file_mode") or "wiki_only") == "wiki_only"
    root = _user_root(request) if space == "mine" else WIKI_ROOT.resolve()
    act_sp, act_inner = _split_space(active_path)
    act_for_tree = act_inner if act_sp == space else ""
    @lru_cache(maxsize=None)
    def _visible(rel):
        if any(p.startswith(".") for p in Path(rel).parts): return False
        full_rel = _join_space(space, rel)
        if not _can_view(request, full_rel): return False
        if wiki_only and not (root / rel).is_dir() and Path(rel).suffix.lower() != ".md": return False
        return True
    ctx_url = f"{_P}/ctx_menu_mine" if space == "mine" else f"{_P}/ctx_menu"
    tree = UI.tree(items=root, rel_to=root, mode="file", active=act_for_tree, options={"post": "/im/in", "target": "body", "swap": "none", "extra_vals": {"type": "wiki_nav_link", "space": space, "label": ""}}, context_menu_url=ctx_url, visible_fn=_visible, label_fn=display_name)
    if space == "mine" and not any(x for x in root.iterdir() if not x.name.startswith(".")):
        return f"""<div style="padding:.8rem;color:var(--text_muted);font-size:.75rem">Your Personal Drive (<code>_users/{UI.escape(_username(request))}/</code>) is empty. Click &#x2795; above to create a page or folder, or use FMS to upload files.</div>"""
    return tree

# --- State ---

async def wiki_state(request: Request, state: dict = None) -> dict:
    if state is not None:
        await ENV["set_state"](request, state, scope="user", namespace="wiki")
        return state
    state = await ENV["get_state"](request, scope="user", namespace="wiki") or {}
    state.setdefault("tabs", {"home": {"id": "home", "path": "home.md", "label": "Home", "icon": "&#x1F3E0;", "order": 0}})
    state.setdefault("active", "home")
    state.setdefault("space", "common")
    return state

def _ensure_home_exists():
    home = WIKI_ROOT / "home.md"
    if home.exists(): return
    default_src = Path(__file__).parent / "static" / "home_default.md"
    text = default_src.read_text(encoding="utf-8") if default_src.exists() else "# Welcome to the Wiki\n\nThis is the home page. Edit it to get started.\n"
    if (WIKI_ROOT / "Information").exists(): text += "\n\n## Getting Started\n\n- [[Information/getting_started|Getting Started]]\n- [[Information/about|About This Server]]\n"
    if (WIKI_ROOT / "Modules").exists(): text += "\n\n## Installed Modules\n\n- [[Modules|Browse module documentation]]\n"
    home.write_text(text, encoding="utf-8")

# --- IM intent handlers ---

async def _intent_switch_space(request, payload, imr):
    sp = "mine" if payload.get("space") == "mine" else "common"
    state = await wiki_state(request)
    state["space"] = sp
    await wiki_state(request, state)
    active_path = state.get("tabs", {}).get(state.get("active", ""), {}).get("path", "")
    imr.oob(_space_bar_html(sp, _username(request)), "wiki-space-bar")
    return imr.oob(_wiki_tree_html(request, active_path, sp), "wiki-tree-panel")

async def _intent_wiki_link(request, payload, imr):
    raw_rel = payload.get("path")
    if not raw_rel: return imr
    space = payload.get("space") or ""
    rel = raw_rel if _is_mine(raw_rel) else _join_space("mine" if space == "mine" else "common", raw_rel)
    try: p = resolve_path(rel, request)
    except Exception: return imr
    if not p.exists() or p.is_dir(): return imr
    mode = (SM.get("link_mode") or "same_tab") if SM else "same_tab"
    sp, _ = _split_space(rel)
    icon = "&#x1F464;" if sp == "mine" else "&#x1F4C4;"
    if mode == "same_tab":
        state = await wiki_state(request)
        active = state.get("active")
        if active and active in state["tabs"]:
            TM.push_history(state["tabs"][active], state["tabs"][active].get("path", ""))
            state["tabs"][active]["path"], state["tabs"][active]["label"], state["tabs"][active]["icon"] = rel, display_name(p.name), icon
            await wiki_state(request, state)
            imr.oob(_right_sidebar(rel, request), "wiki-right-bar")
            return await TM._push(request, state, imr)
    tid = f"wiki-{abs(hash(rel)) % 0xFFFFFF:06x}"
    imr.oob(_right_sidebar(rel, request), "wiki-right-bar")
    return await TM._open(request, {"id": tid, "path": rel, "label": display_name(p.name), "icon": icon}, imr)

# --- Access Control ---

def _rules_path() -> Path: return DATA_DIR / "access_rules.json"
def _tags_path() -> Path: return DATA_DIR / "tags.json"
_JSON_CACHE = {}

def _cached_json(p: Path, empty):
    if not p.exists(): return empty
    t = p.stat().st_mtime_ns
    if _JSON_CACHE.get(p, (None,))[0] != t: _JSON_CACHE[p] = (t, json.loads(p.read_text()))
    return _JSON_CACHE[p][1]

def _load_rules() -> list: return _cached_json(_rules_path(), [])
def _save_rules(rules: list): _rules_path().write_text(json.dumps(rules, indent=2))
def _load_tags() -> dict: return _cached_json(_tags_path(), {})
def _save_tags(tags: dict): _tags_path().write_text(json.dumps(tags, indent=2))

def _matching_rules(rel_path: str, scope: str) -> list:
    tags = _load_tags().get(rel_path, [])
    out = []
    for r in _load_rules():
        if r.get("scope") != scope: continue
        if r["target_type"] == "path" and (rel_path == r["target"] or rel_path.startswith(r["target"].rstrip("/") + "/")): out.append(r)
        elif r["target_type"] == "tag" and r["target"] in tags: out.append(r)
    return out

def _rule_allows(rel_path: str, user, scope: str) -> bool:
    rules = _matching_rules(rel_path, scope)
    if not rules: return True
    subjects = {user.username, f"role:{user.role}"} if user else set()
    for r in rules:
        allowed = bool(set(r.get("subjects", [])) & subjects)
        if r["mode"] == "whitelist" and not allowed: return False
        if r["mode"] == "blacklist" and allowed: return False
    return True

def _can_edit(request: Request, rel_path: str = "") -> bool:
    if not getattr(request.state, "user", None): return False
    if _is_mine(rel_path): return True   # every user owns and edits their own Personal Drive
    role = getattr(request.state.user, "role", "user")
    if role == "admin": return True
    roles = [r.strip() for r in (SM.get("edit_roles") or "admin").split(",") if r.strip()] if SM else ["admin"]
    if role not in roles: return False
    return _rule_allows(rel_path, request.state.user, "edit") if rel_path else True

def _can_view(request: Request, rel_path: str = "") -> bool:
    if not getattr(request.state, "user", None): return False
    if _is_mine(rel_path): return True   # strictly resolved to request.state.user's own _users/<username>/
    role = getattr(request.state.user, "role", "user")
    if role == "admin": return True
    view_roles = [r.strip() for r in (SM.get("view_roles") or "").split(",") if r.strip()] if SM else []
    if view_roles and role not in view_roles: return False
    return _rule_allows(rel_path, request.state.user, "view") if rel_path else True

# --- Module Initialization ---

async def _wiki_get_tab(request, did):
    state = await wiki_state(request)
    tab = state.get("tabs", {}).get(did)
    return tab if tab and _can_view(request, tab.get("path", "")) else None

def init_module(env: dict):
    global ENV, IM, TM, SM, DE, BI, UI, FM, WIKI_ROOT, USERS_ROOT
    ENV.update(env)
    UI = ENV["templates"].env.globals.get("UI")
    BI = ENV["tools"]["built_ins"]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    WIKI_ROOT.mkdir(parents=True, exist_ok=True)
    USERS_ROOT.mkdir(parents=True, exist_ok=True)
    _ensure_home_exists()
    SM = BI.SettingsPanel("Wiki", [BI.SettingsGroup("defaults", "Settings", [
        BI.SettingField("title", "Wiki Title", "text", "Wiki"),
        BI.SettingField("edit_roles", "Common Edit Access (roles)", "text", "admin", hint="Comma-separated roles allowed to edit Common Drive (_common/). Users always edit their own Personal Drive."),
        BI.SettingField("view_roles", "Common View Access (roles)", "text", "", hint="Empty = all authenticated users."),
        BI.SettingField("file_mode", "File visibility", "select", "wiki_only", options=[("wiki_only", "Markdown pages only"), ("all_files", "All files")]),
        BI.SettingField("link_mode", "Wiki-link navigation", "select", "same_tab", options=[("same_tab", "Navigate the current tab"), ("new_tab", "Open each page in its own tab")]),
        BI.SettingField("loose_breaks", "Treat every Enter as a paragraph break", "checkbox", False, hint="Off (default): a single Enter is a soft line break, a blank line starts a new paragraph. On: every line gets full paragraph spacing."),
    ], json_path=str(DATA_DIR / "settings.json"))])
    IM = ENV["InterfaceManager"](nesting_level=1, db_path=f"""{ENV["data_dir"]}/im_registry.db""")
    TM = BI.TabManager(namespace="wiki", tab_bar_id="wiki-tab-bar", content_id="wiki-workspace", render_content_fn=_render_active_tab, intent_prefix="wiki", IM=IM, scope="user", empty={"tabs": {"home": {"id": "home", "path": "home.md", "label": "Home", "icon": "&#x1F3E0;", "order": 0}}, "active": "home"}, nesting_level=1, show_back=True)
    FM = BI.FileManager(WIKI_ROOT)
    IM.scripts["wiki_nav_link"] = [_intent_wiki_link]
    IM.scripts["wiki_switch_space"] = [_intent_switch_space]

    class _WikiEditor(BI.PortalEditor):
        def render_preview(self, content: str, **kwargs) -> str:
            path = kwargs.pop("path", "")
            req = kwargs.pop("request", None)
            sp, inner = _split_space(path)
            base_dir = str(Path(inner).parent) if inner and Path(inner).parent != Path(".") else ""
            def wikify(text):
                text = re.sub(r'!\[\[([^\]]+)\]\]', lambda m: _wiki_embed(m, base_dir, sp), text)
                text = re.sub(r'\[\[([^\]]+)\]\]', lambda m: _wiki_link(m, base_dir, sp, req), text)
                return text
            kwargs["post_escape_fn"] = wikify
            return super().render_preview(content, **kwargs)

        async def _im_settings(self, request, payload, imr):
            doc = await self._get_doc_from_state(request, payload)
            state = await wiki_state(request)
            did = doc["id"]; tab = state.get("tabs", {}).get(did)
            if tab:
                s = tab.setdefault("settings", {})
                for k in ("view", "wrap", "font", "zoom", "border", "interactive"):
                    if k in payload: s[k] = payload[k]
                await wiki_state(request, state)
                doc["settings"] = s
            return imr.raw(self.render_shell(doc, include_css=False))

        async def _im_save(self, request, payload, imr):
            did = payload.get("branch", "default")
            state = await wiki_state(request)
            tab = state.get("tabs", {}).get(did)
            if not tab or not _can_edit(request, tab.get("path", "")): return imr.raw('<span style="color:#ff5f5f;font-size:.7rem">&#x26A0; denied</span>')
            try:
                content = payload.get("content", "")
                sp, inner = _split_space(tab["path"])
                _fm_for(request, sp).write(inner, content)
                s = tab.get("settings", {})
                rendered = self.render_preview(content, zoom=s.get("zoom", 1.0), task_interactive=s.get("interactive", False), doc_id=did, path=tab["path"], request=request, **self.render_kwargs_fn())
                imr.oob(rendered, f"editor-preview-{did}")
                return imr.raw('<span style="color:var(--accent);font-size:.7rem">&#x2713;</span>')
            except Exception as e:
                return imr.raw(f'<span style="color:#ff5f5f;font-size:.7rem">&#x26A0; {UI.escape(str(e))}</span>')

    DE = _WikiEditor(base_url=_P, autosave_delay="2000ms", enable_graphviz=True, intent_prefix="wiki", IM=IM, nesting_level=1, file_manager=FM, get_tab=_wiki_get_tab, theme=env.get("theme", {}), render_kwargs_fn=lambda: {"loose_breaks": bool(SM.get("loose_breaks"))})
    if "register_service" in ENV: ENV["register_service"]("wiki", {"pages": pages, "append": append})
    print("[Wiki] ready (Common + Personal Drive lenses)")

# --- For other modules (the "wiki" service) ---

def pages(request=None, include_mine: bool = False) -> list:
    """Every Markdown page under Common Drive (and optionally Personal Drive as '@mine/...')."""
    out = sorted(r for r in (p.relative_to(WIKI_ROOT).as_posix() for p in WIKI_ROOT.rglob("*.md")) if not any(x.startswith(".") for x in Path(r).parts) and (request is None or _can_edit(request, r)))
    if include_mine and request is not None:
        ur = _user_root(request)
        out += sorted(f"{MINE_PRE}/{r}" for r in (p.relative_to(ur).as_posix() for p in ur.rglob("*.md")) if not any(x.startswith(".") for x in Path(r).parts))
    return out

def append(request, path: str, text: str) -> str:
    """Adds text at the end of a page (Common or '@mine/...'), creating missing folders/pages."""
    rel = str(path).strip().lstrip("/")
    sp, inner = _split_space(rel)
    if not inner.endswith(".md") or ".." in Path(inner).parts: raise ValueError(f"not a wiki page path: {rel}")
    if not _can_edit(request, rel): raise PermissionError(f"you may not edit {rel}")
    p = resolve_path(rel, request)
    p.parent.mkdir(parents=True, exist_ok=True)
    old = p.read_text(encoding="utf-8") if p.exists() else "# " + Path(inner).stem.replace("_", " ").replace("-", " ") + "\n"
    p.write_text(f"{old.rstrip()}\n\n{str(text).strip()}\n", encoding="utf-8")
    return rel

# --- Rendering ---

async def _render_active_tab(request, state):
    active_id = state.get("active")
    if not active_id or active_id not in state.get("tabs", {}):
        state.setdefault("tabs", {})["home"] = {"id": "home", "path": "home.md", "label": "Home", "icon": "&#x1F3E0;", "order": 0}
        state["active"] = "home"
    tab = state["tabs"][state["active"]]
    return state, _render_document(tab.get("path") or "home.md", tab, request)

def _render_document(path: str, tab: dict, request: Request) -> str:
    if not _can_view(request, path): return '<div style="padding:1.5rem;color:#ff5f5f">Access denied for this page.</div>'
    try: p = resolve_path(path, request)
    except Exception as e: return f'<div style="padding:1.5rem;color:#ff5f5f">Resolve Error: {UI.escape(str(e))}</div>'
    if not p.exists(): return f'<div style="padding:1.5rem;color:#ff5f5f"><strong>File not found</strong><br>Requested path: {UI.escape(path)}</div>'
    ext = p.suffix.lower()
    raw_u = f"{_P}/raw/{urllib.parse.quote(path, safe='/')}"
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"): return f'<div style="height:100%;display:flex;align-items:center;justify-content:center;padding:1rem"><img src="{raw_u}" style="max-width:100%;max-height:100%;object-fit:contain;border-radius:var(--radius)"></div>'
    if ext == ".pdf": return f'<iframe src="{raw_u}" style="width:100%;height:100%;border:none"></iframe>'
    try: content = p.read_text(encoding="utf-8")
    except Exception as e: return f'<div style="padding:1.5rem;color:#ff5f5f">Read error: {UI.escape(str(e))}</div>'
    if ext in (".py", ".sh", ".vbs", ".bat"): content = f'```{content}```'
    return DE.render_shell({"id": tab.get("id", f"wiki-{abs(hash(path)):06x}"), "title": p.name, "content": content, "path": path, "request": request}, settings=tab.get("settings", {"view": "preview", "wrap": True}))

def _right_sidebar(active_path: str = "", request: Request = None) -> str:
    info = ""
    if active_path and active_path != "home.md":
        try:
            sp, inner = _split_space(active_path)
            p = resolve_path(active_path, request); st = p.stat()
            sz = f"{st.st_size // 1024:.0f} KB" if st.st_size >= 1024 else f"{st.st_size} B"
            mt = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            wc = len(p.read_text(encoding="utf-8", errors="ignore").split()) if p.suffix == ".md" else 0
            tags = ", ".join(_load_tags().get(_tag_key(active_path, request), [])) or "(none - right-click in tree to add)"
            sp_lbl = f"Personal (_users/{_username(request)}/)" if sp == "mine" else "Common (_common/)"
            info = f"""<div style="padding:.5rem .7rem; border-bottom:var(--border-thick) solid var(--border); flex-shrink:0">
                           <div style="margin-bottom:.3rem">File Info</div>
                           <div style="line-height:1.9; overflow-wrap:anywhere">
                               <span class="chip">{UI.escape(sp_lbl)}</span><br>{UI.escape(inner or active_path)}
                               <br>Size: {sz}{f"<br>Words: {wc:,}" if wc else ""}<br>Modified: {mt}<br>Tags: {UI.escape(tags)}
                           </div>
                       </div>"""
        except Exception: pass

    md_rows = [("**bold** *italic* ***both***", ""), ("~~strike~~ ==highlight==", ""),
               ("^super^ ~sub~", ""), ("# H1 to ###### H6", ""),
               ("![[file.png]]", "asset embed - image/video/pdf by extension, link fallback otherwise"),
               (":::details Title ... :::", "collapsible block"),
               ("[label](url)  ![alt](url)", "links"), ("[[page]]  [[page\\|Display]]", "wiki link (use common: or mine: to cross spaces)"),
               ("`code`  ```fenced```", "always shown literally, never interpreted"), ("- item  1. ordered", "lists"),
               ("- [x] done  - [ ] open", "tasks"), ("> blockquote", ""),
               ("| col | col |", "table"), ("[^id]  [^id]: text", "footnote"),
               ("Term\\n: Definition", "def list"), ("\\* \\_ \\` \\[ \\]", "escape a special character - shows it literally")]
    md_ref = "".join(f"""<div><code>{r}</code>{f" <span style='color:var(--text_muted);'>{h}</span>" if h else ""}</div>""" for r, h in md_rows)
    dot_ref = """<code style="white-space:pre; display:block">```dot\ndigraph G {\n  rankdir=LR;\n  A [shape=box];\n  A -> B -> C;\n  node [style=filled];\n}\n```</code>"""

    def _sec(label, body, open_=False):
        return f"""<details {"open" if open_ else ""} style="border-bottom:var(--border-thick) solid var(--border)">
                        <summary style="cursor:pointer; list-style:none; padding:.2rem .4rem; user-select:none">{label}</summary>
                        <div style="padding:.2rem .4rem .4rem;">{body}</div>
                    </details>"""
    return f"""<div style="display:flex; flex-direction:column; height:100%; overflow:hidden">{info}<div style="flex:1; overflow-y:auto">{_sec("Markdown Reference", md_ref, open_=True)}{_sec("Graphviz DOT", dot_ref)}</div></div>"""

# --- CSS ---

CSS = """
.wiki-link { text-decoration: none; }
.wiki-link:hover { opacity: .8; }
.wiki-tree-row:hover .tree-ctx-btn { opacity: 1; }
"""

# --- Main route ---

@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not request.state.user: return RedirectResponse(url="/login")
    state = await wiki_state(request)
    space = state.get("space") or "common"
    state, content = await _render_active_tab(request, state)
    tab_bar = await TM.tab_bar_fn(state, "wiki-tab-bar", "wiki", 1)
    wiki_title = (SM.get("title") or "Wiki") if SM else "Wiki"
    active_path = state.get("tabs", {}).get(state.get("active", ""), {}).get("path", "")
    left = f"""<div style="display:flex; flex-direction:column; height:100%; overflow:hidden">
                    <div style="padding:.2rem .4rem;border-bottom:var(--border-thick) solid var(--border); display:flex;align-items:center; gap:.3rem; flex-shrink:0; background:var(--bg_panel)">
                        <span style="font-size:.82rem;font-weight:600;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{UI.escape(wiki_title)}</span>
                        <button class="btn-icon" style="font-size:.8rem" title="New file / folder / upload" hx-get="{_P}/new_modal" hx-target="#wiki-new-modal" hx-swap="innerHTML">&#x2795;</button>
                        <button class="btn-icon" style="font-size:.8rem" hx-get="{_P}/settings" hx-target="#wiki-workspace" hx-swap="innerHTML" title="Settings">&#x2699;</button>
                    </div>
                    <div id="wiki-space-bar">{_space_bar_html(space, _username(request))}</div>
                    <div id="wiki-tree-panel" style="flex:1; overflow-y:auto; font-size:.7rem;">{_wiki_tree_html(request, active_path, space)}</div>
                </div>"""
    right = f"""<div id="wiki-right-bar" style="height:100%;overflow:hidden">{_right_sidebar(active_path, request)}</div>"""
    return ENV["templates"].TemplateResponse(name="base.html", request=request, context={
        "request": request, "user": request.state.user, "nesting_level": 1, "extra_css": CSS + DE.CSS, "shell_id": IM.branch_id,
        "content": f"""<div id="wiki-workspace" style="height:100%;overflow:hidden">{content}</div><div id="wiki-new-modal"></div>""",
        "extra_script": ENV["tools"]["built_ins"].PORTAL_EDITOR_JS, "code_mirror": True,
        "toolbars": {"top": UI.toolbar(side="top", content=tab_bar, size="2.5rem", id="wiki-top", nesting_level=1, start_open=True, locked=True),
                     "left": UI.toolbar(side="left", content=left, size="18rem", id="wiki-left", nesting_level=1, start_open=False, resizable=True),
                     "right": UI.toolbar(side="right", content=right, size="18rem", id="wiki-right", nesting_level=1, start_open=False, resizable=True)}})

# --- Static / settings ---

@router.get("/raw/{path:path}")
async def serve_raw(request: Request, path: str):
    if _is_mine(path):
        if not request.state.user: raise HTTPException(403)
    elif not (request.state.user and _can_view(request, path)) and "public" not in _load_tags().get(path, []):
        raise HTTPException(403)
    p = resolve_path(path, request)
    if not p.exists(): raise HTTPException(404)
    return FileResponse(p)

@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    g = SM.get_group("defaults")
    body = f"""<form hx-post="{_P}/settings/save" hx-target="#settings-status" style="display:flex;flex-direction:column;gap:.6rem">{g.render(g.load())}<button type="submit" class="button" style="margin-top:.5rem">Save</button><div id="settings-status" style="font-size:.75rem;min-height:1rem"></div></form>
    <div style="margin-top:1.5rem;padding-top:1rem;border-top:var(--border-thick) solid var(--border)"><button class="ui-btn" hx-get="{_P}/access" hx-target="#wiki-workspace" hx-swap="innerHTML">Per-Page Access Rules (Common) &#x2192;</button></div>"""
    return HTMLResponse(SM.page_shell(body, close_url=f"{_P}/close_settings", target_id="wiki-workspace"))

@router.post("/settings/save", response_class=HTMLResponse)
async def settings_save(request: Request):
    SM.get_group("defaults").save(dict(await request.form()))
    return HTMLResponse('<span style="color:var(--accent)">&#x2713; Saved</span>')

@router.get("/new_modal", response_class=HTMLResponse)
async def new_modal(request: Request):
    state = await wiki_state(request)
    space = state.get("space") or "common"
    if space == "common" and not _can_edit(request): space = "mine"
    if space == "mine" and not request.state.user: return HTMLResponse("Unauthorized", status_code=403)
    root = _user_root(request) if space == "mine" else WIKI_ROOT.resolve()
    dirs = await asyncio.to_thread(_list_dirs_fast, root)
    if space == "common": dirs = [d for d in dirs if _can_view(request, d)]
    sp_lbl = f"My Files (_users/{_username(request)}/)" if space == "mine" else "Common (_common/)"
    picker = f'<div style="font-size:.72rem;color:var(--text_muted);margin-bottom:.2rem">Space: <b>{UI.escape(sp_lbl)}</b></div>{_dir_select_html(dirs, "wiki-new-parent", "parent")}'
    return HTMLResponse(BI.new_item_modal_html("wiki-new", f"{_P}/new?space={space}", picker, target_id="wiki-tree-panel", swap="innerHTML"))

@router.post("/new", response_class=HTMLResponse)
async def new_item(request: Request, space: str = Query("common"), parent: str = Form(""), kind: str = Form("file"), name: str = Form(""), upload: List[UploadFile] = File(None), rel_paths: str = Form("[]")):
    sp = "mine" if space == "mine" else "common"
    parent_full = _join_space(sp, parent)
    if not _can_edit(request, parent_full): return HTMLResponse("Unauthorized", status_code=403)
    base = resolve_path(parent_full, request)
    fm = _fm_for(request, sp)
    written = []
    if kind in ["upload", "upload_folder"]:
        if upload:
            paths = json.loads(rel_paths)
            for file, path in zip(upload, paths):
                dest = resolve_path(_join_space(sp, f"{parent.strip('/')}/{path}" if parent.strip("/") else path), request)
                dest.parent.mkdir(parents=True, exist_ok=True)
                size = 0
                with dest.open("wb") as f:
                    while chunk := await file.read(65536):
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES: raise HTTPException(status_code=413, detail=f"{path} exceeds {MAX_UPLOAD_BYTES // 1024 // 1024}MB limit")
                        f.write(chunk)
                written.append(dest)
    elif kind == "folder":
        if name.strip():
            d_new = resolve_path(_join_space(sp, f"{parent.strip('/')}/{name.strip()}" if parent.strip("/") else name.strip()), request)
            d_new.mkdir(parents=True, exist_ok=True)
            written.append(d_new)
    else:
        if name.strip():
            n_clean = name.strip()
            target = resolve_path(_join_space(sp, f"{parent.strip('/')}/{n_clean}" if parent.strip("/") else n_clean), request)
            if not target.suffix: target = target.with_suffix(".md")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists(): target.write_text("", encoding="utf-8")
            written.append(target)
    if written: fm._trigger_change([str(p.resolve()) for p in written], "created")
    return HTMLResponse(_wiki_tree_html(request, "", sp))

def _ctx_menu_html(request: Request, full_path: str) -> str:
    if not _can_edit(request, full_path): return ""
    sp, inner = _split_space(full_path)
    tags = ",".join(_load_tags().get(_tag_key(full_path, request), []))
    return f"""<div style="padding:.3rem .5rem;display:flex;flex-direction:column;gap:.25rem;font-size:.75rem">
        <form hx-post="{_P}/tags/set" hx-target="this" hx-swap="outerHTML" style="display:flex;gap:.3rem">
            <input type="hidden" name="path" value="{UI.escape(full_path)}">
            <input type="text" name="tags" value="{UI.escape(tags)}" placeholder="tags, comma-sep" class="module-select" style="font-size:.7rem;flex:1">
            <button class="btn-icon" style="font-size:.7rem">&#x2713;</button>
        </form>
        <form hx-post="{_P}/rename" hx-target="#wiki-tree-panel" hx-swap="innerHTML" style="display:flex;gap:.3rem">
            <input type="hidden" name="path" value="{UI.escape(full_path)}">
            <input type="text" name="new_name" placeholder="new name" value="{UI.escape(Path(inner).name)}" class="module-select" style="font-size:.7rem;flex:1">
            <button class="btn-icon" style="font-size:.7rem" title="Rename">&#x270E;</button>
        </form>
        <button class="btn-icon" style="text-align:left" hx-post="{_P}/duplicate" hx-vals='{UI.escape(json.dumps({"path": full_path}))}' hx-target="#wiki-tree-panel" hx-swap="innerHTML">&#x2398; Duplicate</button>
        <button class="btn-icon" style="text-align:left" hx-get="{_P}/move_modal?path={urllib.parse.quote(full_path)}" hx-target="#wiki-new-modal" hx-swap="innerHTML">&#x21C4; Move</button>
        <button class="btn-icon" style="text-align:left;color:#ff5f5f" hx-get="{_P}/delete_confirm?path={urllib.parse.quote(full_path)}" hx-target="#wiki-new-modal" hx-swap="innerHTML">&#x2715; Delete</button>
    </div>"""

@router.get("/ctx_menu", response_class=HTMLResponse)
async def ctx_menu(request: Request, path: str):
    return HTMLResponse(_ctx_menu_html(request, path))

@router.get("/ctx_menu_mine", response_class=HTMLResponse)
async def ctx_menu_mine(request: Request, path: str):
    return HTMLResponse(_ctx_menu_html(request, _join_space("mine", path)))

@router.post("/tags/set", response_class=HTMLResponse)
async def tags_set(request: Request, path: str = Form(...), tags: str = Form("")):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    t = _load_tags()
    vals = [x.strip() for x in tags.split(",") if x.strip()]
    if _is_mine(path): vals = [x for x in vals if x.lower() != "public"]   # Personal Drive files cannot be tagged public
    t[_tag_key(path, request)] = vals
    _save_tags(t)
    return HTMLResponse('<span style="color:var(--accent);font-size:.7rem">&#x2713; saved</span>')

@router.get("/move_modal", response_class=HTMLResponse)
async def move_modal(request: Request, path: str):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    sp, inner = _split_space(path)
    can_common = _can_edit(request, "")
    c_dirs = await asyncio.to_thread(_list_dirs_fast, WIKI_ROOT.resolve()) if can_common else []
    m_dirs = await asyncio.to_thread(_list_dirs_fast, _user_root(request))
    if can_common: c_dirs = [d for d in c_dirs if _can_view(request, d)]
    cur_parent = "" if Path(inner).parent == Path(".") else Path(inner).parent.as_posix()
    uname = _username(request)
    radios = []
    if can_common:
        radios.append(f"""<label style="display:flex;align-items:center;gap:.35rem;font-size:.8rem;cursor:pointer"><input type="radio" name="dest_space" value="common"{" checked" if sp == "common" else ""} onchange="wikiMoveSp('common')"> Common Drive (_common/)</label>""")
    radios.append(f"""<label style="display:flex;align-items:center;gap:.35rem;font-size:.8rem;cursor:pointer"><input type="radio" name="dest_space" value="mine"{" checked" if sp == "mine" or not can_common else ""} onchange="wikiMoveSp('mine')"> My Files (_users/{UI.escape(uname)}/)</label>""")
    init_sp = sp if (sp == "mine" or can_common) else "mine"
    sel_common = _dir_select_html(c_dirs, "wiki-mv-dir-common", "parent", cur_parent if init_sp == "common" else "", hidden=(init_sp != "common")) if can_common else ""
    sel_mine = _dir_select_html(m_dirs, "wiki-mv-dir-mine", "parent", cur_parent if init_sp == "mine" else "", hidden=(init_sp != "mine"))
    body = f"""<form hx-post="{_P}/move" hx-target="#wiki-tree-panel" hx-swap="innerHTML" onsubmit="setTimeout(function(){{UI_closeModal('wiki-move')}},50)" style="display:flex;flex-direction:column;gap:.55rem">
        <input type="hidden" name="path" value="{UI.escape(path)}">
        <div style="font-size:.75rem;color:var(--text_muted)">Move <b>{UI.escape(inner or path)}</b> to:</div>
        <div style="display:flex;flex-direction:column;gap:.25rem">{"".join(radios)}</div>
        <div><div style="font-size:.72rem;color:var(--text_muted);margin-bottom:.2rem">Destination folder</div>{sel_common}{sel_mine}</div>
        <div><input type="text" name="new_sub" class="module-select" style="width:100%" placeholder="optional new subfolder (e.g. archive/2026)"></div>
        <button type="submit" class="ui-btn">Move</button>
    </form>
    <script>
    function wikiMoveSp(sp){{
        var c = document.getElementById('wiki-mv-dir-common'), m = document.getElementById('wiki-mv-dir-mine');
        if (c) {{ c.style.display = sp === 'common' ? '' : 'none'; c.disabled = sp !== 'common'; }}
        if (m) {{ m.style.display = sp === 'mine' ? '' : 'none'; m.disabled = sp !== 'mine'; }}
    }}
    </script>"""
    return HTMLResponse(UI.modal("wiki-move", "Move Item (Common / My Files)", body))

@router.post("/move", response_class=HTMLResponse)
async def move_item(request: Request, path: str = Form(...), parent: str = Form(""), dest_space: str = Form(""), new_sub: str = Form("")):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    src_sp, src_inner = _split_space(path)
    dst_sp = "mine" if dest_space == "mine" else ("common" if dest_space == "common" else src_sp)
    sub_parts = [x.strip("/") for x in (parent, new_sub) if x and x.strip("/")]
    dst_dir_inner = "/".join(sub_parts)
    dst_dir_full = _join_space(dst_sp, dst_dir_inner)
    if not _can_edit(request, dst_dir_full): return HTMLResponse("Unauthorized destination space", status_code=403)
    src_p = resolve_path(path, request)
    if not src_p.exists(): return HTMLResponse(_wiki_tree_html(request, "", src_sp))
    dst_dir_p = resolve_path(dst_dir_full, request)
    if src_p.is_dir() and (dst_dir_p == src_p or src_p in dst_dir_p.parents):
        return HTMLResponse("Cannot move a folder inside itself", status_code=400)
    dst_dir_p.mkdir(parents=True, exist_ok=True)
    dst_p = dst_dir_p / src_p.name
    if dst_p.exists() and dst_p != src_p:
        stem, suf = (src_p.stem, src_p.suffix) if src_p.is_file() else (src_p.name, "")
        for i in range(2, 1000):
            cand = dst_dir_p / f"{stem}-{i}{suf}"
            if not cand.exists(): dst_p = cand; break
    if dst_p != src_p:
        await asyncio.to_thread(shutil.move, str(src_p), str(dst_p))
        _notify_core([src_p], "deleted")
        _notify_core([dst_p], "created")
        # Migrate tags cleanly (strip 'public' if moved into Personal Drive)
        new_inner = f"{dst_dir_inner}/{dst_p.name}" if dst_dir_inner else dst_p.name
        new_full = _join_space(dst_sp, new_inner)
        old_tk, new_tk = _tag_key(path, request), _tag_key(new_full, request)
        tags = _load_tags()
        if old_tk in tags:
            vals = tags.pop(old_tk)
            if dst_sp == "mine": vals = [x for x in vals if x.lower() != "public"]
            if vals: tags[new_tk] = vals
            _save_tags(tags)
    return HTMLResponse(_wiki_tree_html(request, "", src_sp))

@router.post("/rename", response_class=HTMLResponse)
async def rename_item(request: Request, path: str = Form(...), new_name: str = Form(...)):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    sp, inner = _split_space(path)
    try: _fm_for(request, sp).rename(inner, new_name.strip())
    except Exception as e: return HTMLResponse(f"Rename failed: {UI.escape(str(e))}", status_code=400)
    return HTMLResponse(_wiki_tree_html(request, "", sp))

@router.post("/delete", response_class=HTMLResponse)
async def delete_item(request: Request, path: str = Form(...)):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    sp, _ = _split_space(path)
    p = resolve_path(path, request)
    if p.exists():
        await asyncio.to_thread(shutil.rmtree if p.is_dir() else os.unlink, p)
        _notify_core([p], "deleted")
    return HTMLResponse(_wiki_tree_html(request, "", sp))

@router.get("/close_settings", response_class=HTMLResponse)
async def close_settings(request: Request): return HTMLResponse(await TM.render_active(request))

def _access_rows_html() -> str:
    rules = _load_rules()
    rows = "".join(f"""<tr><td>{r["target_type"]}</td><td style="font-family:var(--font-mono);font-size:.72rem">{UI.escape(r["target"])}</td><td>{r["scope"]}</td><td>{r["mode"]}</td><td style="font-size:.72rem">{", ".join(r.get("subjects", []))}</td><td><button class="btn-icon" style="color:#ff5f5f" hx-delete="{_P}/access/{r["id"]}" hx-target="#wiki-access-rows" hx-swap="outerHTML">&#x2715;</button></td></tr>""" for r in rules) or '<tr><td colspan="6" style="color:var(--text_muted);font-size:.8rem">No rules - all Common pages follow the global edit/view roles.</td></tr>'
    return f'<tbody id="wiki-access-rows">{rows}</tbody>'

@router.get("/access", response_class=HTMLResponse)
async def access_rules_page(request: Request):
    if not _can_edit(request): return HTMLResponse("Unauthorized", status_code=403)
    body = f"""<p style="font-size:.78rem;color:var(--text_muted)">Rules narrow access on Common Drive beyond the global Edit/View roles in Wiki Settings. Target a folder/file path (prefix match) or a tag (set via a page's context menu). Whitelist = only listed subjects may access; blacklist = listed subjects are denied. Subjects: username or role:&lt;role&gt;.</p>
        <form hx-post="{_P}/access/add" hx-target="#wiki-access-rows" hx-swap="outerHTML" style="display:flex;gap:.4rem;flex-wrap:wrap;margin-bottom:1rem;align-items:flex-end">
            <label style="font-size:.72rem;color:var(--text_muted)">Type<select name="target_type" class="module-select" style="margin:0"><option value="path">Path</option><option value="tag">Tag</option></select></label>
            <label style="font-size:.72rem;color:var(--text_muted)">Target<input type="text" name="target" class="module-select" style="margin:0" placeholder="folder/ or page.md or tagname" required></label>
            <label style="font-size:.72rem;color:var(--text_muted)">Scope<select name="scope" class="module-select" style="margin:0"><option value="edit">Edit</option><option value="view">View</option></select></label>
            <label style="font-size:.72rem;color:var(--text_muted)">Mode<select name="mode" class="module-select" style="margin:0"><option value="whitelist">Whitelist</option><option value="blacklist">Blacklist</option></select></label>
            <label style="font-size:.72rem;color:var(--text_muted)">Subjects<input type="text" name="subjects" class="module-select" style="margin:0" placeholder="alice, role:moderator" required></label>
            <button type="submit" class="ui-btn">Add Rule</button>
        </form>
        <table style="width:100%;border-collapse:collapse;font-size:.8rem"><thead><tr style="color:var(--text_muted);border-bottom:var(--border-thick) solid var(--border)"><th>Type</th><th>Target</th><th>Scope</th><th>Mode</th><th>Subjects</th><th></th></tr></thead>{_access_rows_html()}</table>"""
    return HTMLResponse(SM.page_shell(body, close_url=f"{_P}/close_settings", target_id="wiki-workspace", title="Per-Page Access Rules"))

@router.post("/access/add", response_class=HTMLResponse)
async def access_add(request: Request, target_type: str = Form(...), target: str = Form(...), scope: str = Form(...), mode: str = Form(...), subjects: str = Form(...)):
    if not _can_edit(request): return HTMLResponse("Unauthorized", status_code=403)
    rules = _load_rules()
    rules.append({"id": f"r_{uuid.uuid4().hex[:8]}", "target_type": target_type, "target": target.strip(), "scope": scope, "mode": mode, "subjects": [s.strip() for s in subjects.split(",") if s.strip()]})
    _save_rules(rules)
    return HTMLResponse(_access_rows_html())

@router.delete("/access/{rule_id}", response_class=HTMLResponse)
async def access_delete(rule_id: str, request: Request):
    if not _can_edit(request): return HTMLResponse("Unauthorized", status_code=403)
    _save_rules([r for r in _load_rules() if r["id"] != rule_id])
    return HTMLResponse(_access_rows_html())

@router.post("/duplicate", response_class=HTMLResponse)
async def duplicate_item(request: Request, path: str = Form(...)):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    sp, _ = _split_space(path)
    p = resolve_path(path, request)
    if not p.exists() or p.is_dir(): return HTMLResponse(_wiki_tree_html(request, "", sp))
    stem, suffix, n, dest = p.stem, p.suffix, 1, p.with_name(f"{p.stem} (copy){p.suffix}")
    while dest.exists(): n += 1; dest = p.with_name(f"{stem} (copy {n}){suffix}")
    await asyncio.to_thread(shutil.copy2, p, dest)
    _notify_core([dest], "created")
    return HTMLResponse(_wiki_tree_html(request, "", sp))

@router.get("/delete_confirm", response_class=HTMLResponse)
async def delete_confirm(request: Request, path: str):
    if not _can_edit(request, path): return HTMLResponse("Unauthorized", status_code=403)
    p = resolve_path(path, request)
    count = sum(1 for _ in p.rglob("*") if _.is_file()) if p.is_dir() else 1
    warn = f"This folder contains {count} file(s). Deleting it removes everything inside, permanently." if p.is_dir() else "This file will be deleted permanently."
    body = f"""<div style="font-size:.85rem">{warn}</div><div style="display:flex;gap:.5rem;margin-top:1rem">
        <button class="ui-btn" style="color:#ff5f5f" hx-post="{_P}/delete" hx-vals='{UI.escape(json.dumps({"path": path}))}' hx-target="#wiki-tree-panel" hx-swap="innerHTML" hx-on::after-request="UI_closeModal('wiki-delete')">Delete</button>
        <button class="ui-btn" onclick="UI_closeModal('wiki-delete')">Cancel</button>
    </div>"""
    return HTMLResponse(UI.modal("wiki-delete", f"Confirm delete: {Path(path).name}", body))
