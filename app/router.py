"""Multi-brain model router for A.R.S.Y. via Ollama.

Selects between `fast`, `coder`, and `fallback` brains based on prompt keywords,
available system RAM, and models actually installed in Ollama. Automatically
falls back when RAM is insufficient or the preferred model is missing/offline.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import psutil
except ImportError:  # pragma: no cover - graceful fallback before pip install
    psutil = None

try:
    import requests
except ImportError:  # pragma: no cover - graceful fallback before pip install
    requests = None

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ROUTING_CONFIG = ROOT_DIR / "config" / "routing.json"


@dataclass
class RouteDecision:
    """Result of routing a user prompt to a specific local Ollama brain."""

    role: str
    model: str
    reason: str
    fallback_used: bool
    ollama_online: bool
    available_ram_gb: float | None
    total_ram_gb: float | None
    installed_models: list[str] = field(default_factory=list)
    temperature: float = 0.4
    num_ctx: int = 4096


class ModelRouter:
    """Routes prompts to Ollama models defined in config/routing.json."""

    def __init__(
        self,
        config_path: Path | str | None = None,
        ollama_host: str | None = None,
        default_model_override: str | None = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else DEFAULT_ROUTING_CONFIG
        self.ollama_host = (
            ollama_host or os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434"
        ).rstrip("/")
        self.default_model_override = (
            default_model_override or os.getenv("DEFAULT_MODEL") or ""
        ).strip()
        self.config = self._load_config()

    def _load_config(self) -> dict[str, Any]:
        with self.config_path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    @property
    def roles(self) -> dict[str, dict[str, Any]]:
        return self.config.get("roles", {})

    @property
    def default_role(self) -> str:
        return str(self.config.get("default_role", "fast"))

    @property
    def fallback_role(self) -> str:
        return str(self.config.get("fallback_role", "fallback"))

    def get_ram_info(self) -> tuple[float | None, float | None]:
        """Return (available_ram_gb, total_ram_gb) via psutil."""
        if psutil is None:
            return None, None
        try:
            vm = psutil.virtual_memory()
            available_gb = round(vm.available / (1024**3), 2)
            total_gb = round(vm.total / (1024**3), 2)
            return available_gb, total_gb
        except Exception:
            return None, None

    def get_installed_models(self, timeout_seconds: float = 2.5) -> tuple[bool, list[str], str]:
        """Query Ollama /api/tags to check reachability and installed model names."""
        if requests is None:
            return False, [], "Paket 'requests' belum terpasang."

        url = f"{self.ollama_host}/api/tags"
        try:
            resp = requests.get(url, timeout=timeout_seconds)
            resp.raise_for_status()
            payload = resp.json()
            models = [
                str(item.get("name", "")).strip()
                for item in payload.get("models", [])
                if item.get("name")
            ]
            return True, models, "OK"
        except Exception as exc:
            return False, [], f"Ollama tidak dapat dihubungi ({exc.__class__.__name__})"

    @staticmethod
    def _model_is_installed(target_model: str, installed_models: list[str]) -> bool:
        """Match exact model tag or base name (:latest) against Ollama's tag list."""
        target = target_model.strip().lower()
        if not target:
            return False
        installed_lower = {m.strip().lower() for m in installed_models}
        if target in installed_lower:
            return True
        if ":" not in target and f"{target}:latest" in installed_lower:
            return True
        return False

    def detect_preferred_role(self, prompt: str) -> tuple[str, str]:
        """Classify prompt intent into a role from routing.json keywords."""
        text = prompt.lower()
        scores: dict[str, int] = {}

        for role_name, role_cfg in self.roles.items():
            keywords = role_cfg.get("keywords", [])
            score = 0
            for kw in keywords:
                kw_lower = str(kw).lower()
                if not kw_lower:
                    continue
                if re.fullmatch(r"[a-z0-9_]+", kw_lower):
                    if re.search(rf"\b{re.escape(kw_lower)}\b", text):
                        score += 1
                elif kw_lower in text:
                    score += 2
            if score > 0:
                scores[role_name] = score

        if scores:
            best_role = max(
                scores.keys(),
                key=lambda r: (scores[r], int(self.roles[r].get("priority", 0))),
            )
            return best_role, f"Deteksi keyword cocok dengan otak '{best_role}' (skor={scores[best_role]})."

        return self.default_role, f"Menggunakan otak default '{self.default_role}'."

    def _has_enough_ram(
        self,
        role_name: str,
        available_ram_gb: float | None,
        total_ram_gb: float | None,
    ) -> tuple[bool, str]:
        role_cfg = self.roles.get(role_name, {})
        min_ram_gb = float(role_cfg.get("min_ram_gb", 0.0))
        if min_ram_gb <= 0:
            return True, ""
        if total_ram_gb is None and available_ram_gb is None:
            return True, ""

        # Allow running if total RAM meets threshold and at least ~45% of min_ram is free,
        # or if available RAM alone already exceeds min_ram_gb.
        if available_ram_gb is not None and available_ram_gb >= min_ram_gb:
            return True, ""
        if (
            total_ram_gb is not None
            and available_ram_gb is not None
            and total_ram_gb >= min_ram_gb
            and available_ram_gb >= max(1.0, min_ram_gb * 0.45)
        ):
            return True, ""

        return (
            False,
            f"RAM tidak mencukupi untuk '{role_name}' (butuh >= {min_ram_gb:.1f} GB; "
            f"tersedia {available_ram_gb} GB / total {total_ram_gb} GB).",
        )

    def _role_model(self, role_name: str) -> str:
        role_cfg = self.roles.get(role_name, {})
        model = str(role_cfg.get("model", "")).strip()
        if role_name == self.default_role and self.default_model_override:
            return self.default_model_override
        return model

    def select_model(
        self,
        prompt: str,
        manual_override: str | None = None,
        check_ollama: bool = True,
    ) -> RouteDecision:
        """Select the safest runnable model with automatic RAM & availability fallback."""
        available_ram_gb, total_ram_gb = self.get_ram_info()

        ollama_online = False
        installed_models: list[str] = []
        ollama_note = "Pengecekan Ollama dilewati (dry-run)."
        if check_ollama:
            ollama_online, installed_models, ollama_note = self.get_installed_models()

        # 1. Explicit manual model name (outside predefined role names)
        if manual_override and manual_override not in ("auto", "") and manual_override not in self.roles:
            if ollama_online and not self._model_is_installed(manual_override, installed_models):
                fb_role = self.fallback_role
                fb_model = self._role_model(fb_role)
                fb_cfg = self.roles.get(fb_role, {})
                if self._model_is_installed(fb_model, installed_models):
                    return RouteDecision(
                        role=fb_role,
                        model=fb_model,
                        reason=(
                            f"Model manual '{manual_override}' belum terpasang di Ollama; "
                            f"otomatis fallback ke '{fb_model}'."
                        ),
                        fallback_used=True,
                        ollama_online=ollama_online,
                        available_ram_gb=available_ram_gb,
                        total_ram_gb=total_ram_gb,
                        installed_models=installed_models,
                        temperature=float(fb_cfg.get("temperature", 0.3)),
                        num_ctx=int(fb_cfg.get("num_ctx", 2048)),
                    )
            return RouteDecision(
                role="manual",
                model=manual_override,
                reason=f"Override manual pengguna ke model '{manual_override}'.",
                fallback_used=False,
                ollama_online=ollama_online,
                available_ram_gb=available_ram_gb,
                total_ram_gb=total_ram_gb,
                installed_models=installed_models,
            )

        # 2. Determine target role (manual role override vs keyword auto-routing)
        if manual_override in self.roles:
            preferred_role = manual_override
            base_reason = f"Override manual ke otak '{preferred_role}'."
        else:
            preferred_role, base_reason = self.detect_preferred_role(prompt)

        # Build fallback candidate order without duplicates
        candidates: list[str] = []
        for candidate in (preferred_role, self.default_role, self.fallback_role):
            if candidate in self.roles and candidate not in candidates:
                candidates.append(candidate)

        rejection_reasons: list[str] = []
        for idx, role_name in enumerate(candidates):
            role_cfg = self.roles[role_name]
            model_name = self._role_model(role_name)
            ram_ok, ram_msg = self._has_enough_ram(role_name, available_ram_gb, total_ram_gb)

            if not ram_ok and role_name != self.fallback_role:
                rejection_reasons.append(ram_msg)
                continue

            if check_ollama and ollama_online:
                if not self._model_is_installed(model_name, installed_models):
                    rejection_reasons.append(
                        f"Model '{model_name}' (otak '{role_name}') belum terpasang di Ollama."
                    )
                    continue

            fallback_used = idx > 0 or (role_name == self.fallback_role and preferred_role != self.fallback_role)
            if rejection_reasons:
                reason = " ".join(rejection_reasons) + f" Beralih ke '{role_name}' ({model_name})."
            else:
                reason = base_reason
                if check_ollama and not ollama_online:
                    reason += f" ({ollama_note})"

            return RouteDecision(
                role=role_name,
                model=model_name,
                reason=reason,
                fallback_used=fallback_used,
                ollama_online=ollama_online,
                available_ram_gb=available_ram_gb,
                total_ram_gb=total_ram_gb,
                installed_models=installed_models,
                temperature=float(role_cfg.get("temperature", 0.4)),
                num_ctx=int(role_cfg.get("num_ctx", 4096)),
            )

        # 3. Ollama is online, none of the configured 3 models are installed -> use first installed model if any
        if check_ollama and ollama_online and installed_models:
            alt_model = installed_models[0]
            fb_cfg = self.roles.get(self.fallback_role, {})
            return RouteDecision(
                role=self.fallback_role,
                model=alt_model,
                reason=(
                    " ".join(rejection_reasons)
                    + f" Menggunakan model terpasang yang tersedia: '{alt_model}'."
                ),
                fallback_used=True,
                ollama_online=True,
                available_ram_gb=available_ram_gb,
                total_ram_gb=total_ram_gb,
                installed_models=installed_models,
                temperature=float(fb_cfg.get("temperature", 0.3)),
                num_ctx=int(fb_cfg.get("num_ctx", 2048)),
            )

        # 4. Final fallback (dry-run / Ollama offline / no models installed at all)
        fb_role = self.fallback_role
        fb_cfg = self.roles.get(fb_role, {})
        fb_model = self._role_model(fb_role) or "qwen2.5:1.5b"
        reason = " ".join(rejection_reasons) if rejection_reasons else base_reason
        if check_ollama and not ollama_online:
            reason = f"{reason} ({ollama_note})".strip()
        elif check_ollama and ollama_online and not installed_models:
            reason = f"{reason} Belum ada model yang di-pull di Ollama.".strip()

        return RouteDecision(
            role=fb_role,
            model=fb_model,
            reason=reason,
            fallback_used=preferred_role != fb_role,
            ollama_online=ollama_online,
            available_ram_gb=available_ram_gb,
            total_ram_gb=total_ram_gb,
            installed_models=installed_models,
            temperature=float(fb_cfg.get("temperature", 0.3)),
            num_ctx=int(fb_cfg.get("num_ctx", 2048)),
        )
