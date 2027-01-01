"""A.R.S.Y. (Arsyadiano Responsive System) — Phase 1 Portable CLI Assistant.

Supports:
- Portable execution from any Windows SSD drive letter (pathlib relative paths).
- Multi-brain Ollama routing (`fast`, `coder`, `fallback`) with ONE persona and ONE memory.
- Interactive CLI commands: `/status`, `/model`, `/memory`, `/sync`, `/fetch`, `/help`, `/exit`.
- Safe dry-run / offline mode if Ollama is not running yet (friendly message, never crashes).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

# Ensure repo root is importable whether invoked as `python app/main.py` or `python -m app.main`
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

from app import __app_name__, __version__
from app.memory_manager import MemoryManager
from app.router import ModelRouter, RouteDecision
from app.sync_manager import SyncManager
from app.tools.web_fetch import WebFetcher

PERSONA_PATH = ROOT_DIR / "config" / "persona.json"
CORE_PROMPT_PATH = ROOT_DIR / "config" / "prompts" / "core_system.md"
MEMORY_EXTRACT_PROMPT_PATH = ROOT_DIR / "config" / "prompts" / "memory_extract.md"
LOGS_DIR = ROOT_DIR / "logs"


def configure_logging() -> logging.Logger:
    """Configure lightweight portable file logger inside logs/arsy.log."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    logger = logging.getLogger("arsy")
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.FileHandler(LOGS_DIR / "arsy.log", encoding="utf-8")
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def load_env_portable() -> Path | None:
    """Load .env from repository root if present."""
    env_path = ROOT_DIR / ".env"
    if load_dotenv is not None and env_path.exists():
        load_dotenv(dotenv_path=env_path, override=False)
        return env_path
    return None


class ArsyApp:
    """Main orchestrator tying unified persona, SQLite memory, router, sync, and safe tools."""

    def __init__(self, dry_run: bool = False) -> None:
        load_env_portable()
        self.logger = configure_logging()
        self.dry_run = dry_run
        self.ollama_host = (os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
        self.ollama_timeout = float(os.getenv("OLLAMA_TIMEOUT_SECONDS") or "90")
        self.auto_memory_extract = (
            os.getenv("AUTO_MEMORY_EXTRACT", "false").strip().lower() in {"1", "true", "yes", "on"}
        )

        self.persona = self._read_json(PERSONA_PATH)
        self.core_prompt_template = CORE_PROMPT_PATH.read_text(encoding="utf-8")
        self.memory_extract_prompt = MEMORY_EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")

        self.memory = MemoryManager()
        self.router = ModelRouter(ollama_host=self.ollama_host)
        self.sync = SyncManager(self.memory)
        self.web_fetcher = WebFetcher()

        self.manual_model_override: str | None = None
        self.session = self.memory.create_session(
            title="Sesi Interaktif A.R.S.Y.",
            active_project=f"{__app_name__} Portable MVP ({__version__})",
        )
        self.logger.info("A.R.S.Y. initialized. root=%s dry_run=%s", ROOT_DIR, self.dry_run)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _format_relevant_memories(self, query: str) -> str:
        found = self.memory.search_memories(query, limit=5)
        if not found:
            found = self.memory.list_memories(limit=5)
        if not found:
            return "- (Belum ada memori tersimpan.)"
        lines = []
        for item in found:
            scope = "local_only" if int(item.get("local_only", 0)) == 1 else "syncable"
            lines.append(
                f"- [{item['category']}] {item['key']} = {item['value']} "
                f"(v{item['version']}, {scope})"
            )
        return "\n".join(lines)

    def build_system_prompt(self, user_prompt: str, decision: RouteDecision) -> str:
        """Render the single unified personality prompt with dynamic context placeholders."""
        role_cfg = self.router.roles.get(decision.role, {})
        role_desc = role_cfg.get("description", "Otak adaptif A.R.S.Y.")
        current_role_text = (
            f"Otak aktif: `{decision.role}` | Model: `{decision.model}`\n"
            f"Deskripsi peran: {role_desc}\n"
            f"Catatan routing: {decision.reason}"
        )
        active_project_text = (
            f"Proyek: {self.session['active_project']}\n"
            f"Device ID: {self.memory.device_id}\n"
            f"Mode Browser: {os.getenv('BROWSER_MODE', 'read_only')} | "
            f"Online Sync: {'aktif' if self.sync.online_sync_enabled else 'nonaktif (offline-first)'}"
        )
        relevant_memories_text = self._format_relevant_memories(user_prompt)

        rendered = self.core_prompt_template
        rendered = rendered.replace("{{CURRENT_ROLE}}", current_role_text)
        rendered = rendered.replace("{{ACTIVE_PROJECT_CONTEXT}}", active_project_text)
        rendered = rendered.replace("{{RELEVANT_MEMORIES}}", relevant_memories_text)
        return rendered

    def _call_ollama_chat(
        self,
        decision: RouteDecision,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[bool, str]:
        """Send a chat request to Ollama /api/chat with graceful error handling."""
        if requests is None:
            return (
                False,
                "Paket 'requests' belum terpasang. Jalankan: pip install -r requirements.txt",
            )

        history_rows = self.memory.get_session_messages(self.session["id"], limit=10)
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for row in history_rows:
            if row["role"] in {"user", "assistant"}:
                messages.append({"role": row["role"], "content": row["content"]})
        if not history_rows or history_rows[-1]["content"] != user_prompt:
            messages.append({"role": "user", "content": user_prompt})

        payload = {
            "model": decision.model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": decision.temperature,
                "num_ctx": decision.num_ctx,
            },
        }
        try:
            resp = requests.post(
                f"{self.ollama_host}/api/chat",
                json=payload,
                timeout=self.ollama_timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            reply = str(data.get("message", {}).get("content", "")).strip()
            if not reply:
                return False, "Ollama mengembalikan respons kosong."
            return True, reply
        except Exception as exc:
            self.logger.warning("Ollama chat error on model=%s: %s", decision.model, exc)
            return False, f"Gagal memanggil model '{decision.model}' ({exc.__class__.__name__}: {exc})"

    def _maybe_extract_memories(self, decision: RouteDecision, user_text: str, assistant_text: str) -> int:
        """Optional lightweight memory extraction using config/prompts/memory_extract.md."""
        if not self.auto_memory_extract or self.dry_run or not decision.ollama_online or requests is None:
            return 0
        payload = {
            "model": decision.model,
            "messages": [
                {"role": "system", "content": self.memory_extract_prompt},
                {
                    "role": "user",
                    "content": f"USER: {user_text}\nASSISTANT: {assistant_text}",
                },
            ],
            "stream": False,
            "options": {"temperature": 0.1},
        }
        try:
            resp = requests.post(f"{self.ollama_host}/api/chat", json=payload, timeout=30)
            resp.raise_for_status()
            raw = str(resp.json().get("message", {}).get("content", "")).strip()
            if raw.startswith("```"):
                raw = raw.strip("`").lstrip("json").strip()
            items = json.loads(raw)
            if not isinstance(items, list):
                return 0
            saved = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key", "")).strip()
                value = str(item.get("value", "")).strip()
                if not key or not value:
                    continue
                self.memory.upsert_memory(
                    key=key,
                    value=value,
                    category=str(item.get("category", "fact")),
                    importance=int(item.get("importance", 3)),
                    source_session_id=self.session["id"],
                    local_only=bool(item.get("local_only", False)),
                )
                saved += 1
            return saved
        except Exception as exc:
            self.logger.debug("Memory extraction skipped: %s", exc)
            return 0

    def handle_chat(self, user_input: str) -> str:
        """Route prompt, call Ollama (or dry-run fallback), and persist messages cleanly."""
        decision = self.router.select_model(
            prompt=user_input,
            manual_override=self.manual_model_override,
            check_ollama=not self.dry_run,
        )
        system_prompt = self.build_system_prompt(user_input, decision)
        self.memory.add_message(
            session_id=self.session["id"],
            role="user",
            content=user_input,
            model_used=decision.model,
            brain_role=decision.role,
        )

        # Dry-run or Ollama offline: return clear friendly message instead of crashing
        if self.dry_run or not decision.ollama_online:
            mode_label = "DRY-RUN" if self.dry_run else "OFFLINE / DRY-RUN"
            reply = (
                f"[{mode_label}] Ollama belum aktif di {self.ollama_host}.\n"
                f"- Otak terpilih  : {decision.role} -> {decision.model}\n"
                f"- Alasan routing : {decision.reason}\n"
                f"- Pesan Anda sudah dicatat ke memori sesi lokal (SQLite).\n"
                f"- Untuk mengaktifkan chat penuh, jalankan `ollama serve` lalu pastikan "
                f"model terpasang (`ollama pull {decision.model}`)."
            )
            self.memory.add_message(
                session_id=self.session["id"],
                role="assistant",
                content=reply,
                model_used=f"dry-run:{decision.model}",
                brain_role=decision.role,
            )
            return reply

        if not decision.installed_models:
            reply = (
                f"[OFFLINE MODEL] Ollama aktif di {self.ollama_host}, tetapi belum ada model yang terpasang.\n"
                f"- Jalankan: ollama pull {decision.model}\n"
                f"- Atau pasang model ringan cadangan: ollama pull qwen2.5:1.5b"
            )
            return reply

        ok, reply = self._call_ollama_chat(decision, system_prompt, user_input)

        # Runtime fallback to lightweight fallback brain if primary call failed
        if not ok and decision.role != self.router.fallback_role:
            fb_role = self.router.fallback_role
            fb_cfg = self.router.roles.get(fb_role, {})
            fb_model = str(fb_cfg.get("model", "qwen2.5:1.5b"))
            if self.router._model_is_installed(fb_model, decision.installed_models):
                fb_decision = RouteDecision(
                    role=fb_role,
                    model=fb_model,
                    reason=f"Fallback runtime setelah '{decision.model}' gagal.",
                    fallback_used=True,
                    ollama_online=True,
                    available_ram_gb=decision.available_ram_gb,
                    total_ram_gb=decision.total_ram_gb,
                    installed_models=decision.installed_models,
                    temperature=float(fb_cfg.get("temperature", 0.3)),
                    num_ctx=int(fb_cfg.get("num_ctx", 2048)),
                )
                ok_fb, reply_fb = self._call_ollama_chat(fb_decision, system_prompt, user_input)
                if ok_fb:
                    decision = fb_decision
                    ok = True
                    reply = f"[Fallback -> {fb_model}]\n{reply_fb}"

        if not ok:
            return (
                f"[PERINGATAN] {reply}\n"
                f"Periksa apakah server Ollama berjalan di {self.ollama_host} atau ketik `/status`."
            )

        self.memory.add_message(
            session_id=self.session["id"],
            role="assistant",
            content=reply,
            model_used=decision.model,
            brain_role=decision.role,
        )
        self._maybe_extract_memories(decision, user_input, reply)
        return f"[{decision.role} | {decision.model}]\n{reply}"

    # ------------------------------------------------------------------
    # CLI Commands
    # ------------------------------------------------------------------
    def cmd_status(self) -> str:
        ollama_online = False
        installed_models: list[str] = []
        ollama_msg = "Mode dry-run aktif (koneksi Ollama dilewati)."
        if not self.dry_run:
            ollama_online, installed_models, ollama_msg = self.router.get_installed_models()

        avail_ram, total_ram = self.router.get_ram_info()
        ram_str = (
            f"{avail_ram:.2f} GB tersedia / {total_ram:.2f} GB total"
            if avail_ram is not None and total_ram is not None
            else "tidak terbaca (psutil belum tersedia)"
        )
        db_stats = self.memory.get_stats()
        sync_stats = self.sync.get_sync_status()
        override_label = self.manual_model_override or "auto"

        return "\n".join(
            [
                f"=== STATUS {__app_name__} ({__version__}) ===",
                f"Root Portable  : {ROOT_DIR}",
                f"OLLAMA_MODELS  : {os.getenv('OLLAMA_MODELS', '(default sistem)')}",
                f"Ollama Host    : {self.ollama_host} -> {'ONLINE' if ollama_online else 'OFFLINE / DRY-RUN'} ({ollama_msg})",
                f"Model Terpasang: {', '.join(installed_models) if installed_models else '(tidak ada / belum dicek)'}",
                f"Mode Routing   : {override_label}",
                f"RAM Sistem     : {ram_str}",
                f"SQLite DB      : {db_stats['db_path']} ({db_stats['db_size_kb']} KB)",
                f"Ringkasan Data : {db_stats['sessions']} sesi | {db_stats['messages']} pesan | "
                f"{db_stats['memories']} memori | {db_stats['tool_logs']} tool logs",
                f"Sync Hybrid    : {'AKTIF' if sync_stats['online_sync_enabled'] else 'NONAKTIF (offline-first)'} | "
                f"pending={sync_stats['pending_memories']} | local_only={sync_stats['protected_local_only_memories']}",
                f"Browser Policy : read_only={self.web_fetcher.policy.get('read_only', True)} | "
                f"allowlist={len(self.web_fetcher.policy.get('allowlist_domains', []))} domain",
            ]
        )

    def cmd_model(self, args: str) -> str:
        arg = args.strip()
        if not arg:
            lines = ["=== KONFIGURASI MULTI-OTAK A.R.S.Y. ==="]
            lines.append(f"Mode aktif saat ini: {self.manual_model_override or 'auto'}")
            for role_name, cfg in self.router.roles.items():
                lines.append(
                    f"- {role_name:<8} -> {cfg.get('model')} "
                    f"(min RAM {cfg.get('min_ram_gb')} GB): {cfg.get('description')}"
                )
            lines.append("Gunakan: /model auto | /model fast | /model coder | /model fallback | /model <nama_model>")
            return "\n".join(lines)

        if arg.lower() == "auto":
            self.manual_model_override = None
            return "Routing model dikembalikan ke mode otomatis (`auto`)."

        self.manual_model_override = arg
        if arg in self.router.roles:
            model_name = self.router.roles[arg].get("model")
            return f"Otak manual diset ke `{arg}` (target model: `{model_name}`)."
        return f"Model manual diset ke `{arg}`. (Akan fallback otomatis jika tidak terpasang di Ollama.)"

    def cmd_memory(self, args: str) -> str:
        arg = args.strip()
        if not arg or arg.lower() == "list":
            items = self.memory.list_memories(limit=25)
            if not items:
                return "Belum ada memori tersimpan. Tambah dengan: /memory add key=nilai [--local]"
            lines = ["=== MEMORI TERSIMPAN ==="]
            for it in items:
                flag = "LOCAL_ONLY" if int(it["local_only"]) == 1 else it["sync_status"].upper()
                lines.append(
                    f"- {it['key']} = {it['value']} "
                    f"[cat={it['category']} | v{it['version']} | {flag}]"
                )
            return "\n".join(lines)

        parts = arg.split(maxsplit=1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "add":
            local_only = False
            if "--local" in rest:
                local_only = True
                rest = rest.replace("--local", "").strip()
            if "=" not in rest:
                return "Format salah. Contoh: /memory add user.name=Arsyadiano atau /memory add catatan=rahasia --local"
            key, value = rest.split("=", 1)
            try:
                saved = self.memory.upsert_memory(
                    key=key,
                    value=value,
                    source_session_id=self.session["id"],
                    local_only=local_only,
                )
            except ValueError as exc:
                return f"Gagal menyimpan memori: {exc}"
            scope = "local_only" if int(saved["local_only"]) == 1 else "syncable"
            return (
                f"Memori `{saved['key']}` {saved['action']} "
                f"(v{saved['version']}, {scope})."
            )

        if sub == "search":
            if not rest:
                return "Gunakan: /memory search <kata_kunci>"
            found = self.memory.search_memories(rest, limit=10)
            if not found:
                return f"Tidak ditemukan memori untuk kata kunci '{rest}'."
            lines = [f"=== HASIL PENCARIAN MEMORI: '{rest}' ==="]
            for it in found:
                lines.append(f"- {it['key']} = {it['value']} (v{it['version']}, {it['category']})")
            return "\n".join(lines)

        if sub in {"delete", "del", "rm"}:
            if not rest:
                return "Gunakan: /memory delete <key>"
            deleted = self.memory.delete_memory(rest)
            return f"Memori `{rest}` dihapus." if deleted else f"Memori `{rest}` tidak ditemukan."

        return (
            "Perintah /memory yang tersedia:\n"
            "- /memory list\n"
            "- /memory add <key>=<value> [--local]\n"
            "- /memory search <query>\n"
            "- /memory delete <key>"
        )

    def cmd_sync(self, args: str) -> str:
        sub = args.strip().lower()
        status = self.sync.get_sync_status()

        if not sub or sub == "status":
            return "\n".join(
                [
                    "=== STATUS SINKRONISASI HYBRID ===",
                    f"ONLINE_SYNC_ENABLED : {status['online_sync_enabled']}",
                    f"Device ID           : {status['device_id']}",
                    f"Pending Memories    : {status['pending_memories']} (hanya local_only = 0)",
                    f"Pending Sessions    : {status['pending_sessions']}",
                    f"Local-Only Protected: {status['protected_local_only_memories']} (tidak pernah di-export)",
                    "Gunakan `/sync export` untuk pratinjau payload atau `/sync snapshot` untuk simpan ke memory/backups/.",
                ]
            )

        if sub in {"export", "dry-run", "snapshot"}:
            save_snapshot = sub == "snapshot"
            payload = self.sync.export_pending_changes(save_snapshot=save_snapshot)
            mem_count = len(payload["records"]["memories"])
            sess_count = len(payload["records"]["sessions"])
            msg = (
                f"Export perubahan pending selesai (local_only=0 saja): "
                f"{mem_count} memori, {sess_count} sesi."
            )
            if save_snapshot and payload.get("snapshot_path"):
                msg += f"\nSnapshot tersimpan di: {payload['snapshot_path']}"
            if not self.sync.online_sync_enabled:
                msg += "\nCatatan: ONLINE_SYNC_ENABLED=false, tidak ada data yang dikirim ke internet."
            return msg

        return "Perintah /sync yang tersedia: /sync status | /sync export | /sync snapshot"

    def cmd_fetch(self, args: str) -> str:
        url = args.strip()
        if not url:
            return "Gunakan: /fetch <https://domain-di-allowlist/...>"
        started = time.perf_counter()
        result = self.web_fetcher.fetch(url)
        elapsed_ms = result.duration_ms or int((time.perf_counter() - started) * 1000)

        self.memory.log_tool_call(
            tool_name="web_fetch",
            input_summary=url,
            output_summary=result.error or f"OK status={result.status_code} chars={len(result.raw_text)}",
            status="ok" if result.ok else "blocked_or_error",
            duration_ms=elapsed_ms,
            session_id=self.session["id"],
            local_only=True,
        )
        if not result.ok:
            return f"[WEB FETCH DIBLOKIR / GAGAL] {result.error}"
        return result.wrapped_output

    @staticmethod
    def cmd_help() -> str:
        return "\n".join(
            [
                "=== PERINTAH A.R.S.Y. ===",
                "/status                 - Lihat status Ollama, RAM, DB SQLite, sync, dan browser policy",
                "/model [auto|role|name] - Lihat atau ganti otak/model aktif",
                "/memory [list|add|search|delete] - Kelola memori jangka panjang",
                "/sync [status|export|snapshot]   - Cek atau export perubahan hybrid sync (local_only=0)",
                "/fetch <url>            - Ambil konten web read-only sesuai browser_policy.json",
                "/help                   - Tampilkan bantuan ini",
                "/exit                   - Keluar dengan bersih",
            ]
        )

    def dispatch_command(self, line: str) -> tuple[bool, str]:
        """Handle slash commands. Returns (should_exit, output_text)."""
        parts = line.strip().split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""

        if cmd in {"/exit", "/quit"}:
            return True, "A.R.S.Y. menutup sesi dengan bersih. Sampai jumpa."
        if cmd == "/status":
            return False, self.cmd_status()
        if cmd == "/model":
            return False, self.cmd_model(args)
        if cmd == "/memory":
            return False, self.cmd_memory(args)
        if cmd == "/sync":
            return False, self.cmd_sync(args)
        if cmd == "/fetch":
            return False, self.cmd_fetch(args)
        if cmd == "/help":
            return False, self.cmd_help()
        return False, f"Perintah tidak dikenal: `{cmd}`. Ketik `/help` untuk daftar perintah."

    def run_cli(self) -> int:
        """Start the interactive CLI loop."""
        persona_name = self.persona.get("name", __app_name__)
        full_name = self.persona.get("full_name", "Arsyadiano Responsive System")
        print(f"\n=== {persona_name} ({full_name}) — {__version__} ===")
        print(self.cmd_status())
        print("\nKetik pesan Anda atau `/help` untuk daftar perintah. Ketik `/exit` untuk keluar.\n")

        while True:
            try:
                user_line = input("Anda > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nA.R.S.Y. > Sesi dihentikan dengan bersih.")
                return 0

            if not user_line:
                continue

            if user_line.startswith("/"):
                should_exit, output = self.dispatch_command(user_line)
                print(f"\nA.R.S.Y. > {output}\n")
                if should_exit:
                    return 0
                continue

            reply = self.handle_chat(user_line)
            print(f"\nA.R.S.Y. > {reply}\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="A.R.S.Y. — Local Portable Multi-Brain AI Assistant (Phase 1 MVP)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Jalankan dalam mode uji/dry-run tanpa memanggil server Ollama.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Cetak status diagnostik lalu keluar (cocok untuk verifikasi cepat).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    app = ArsyApp(dry_run=args.dry_run)
    if args.check:
        print(app.cmd_status())
        return 0
    return app.run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
