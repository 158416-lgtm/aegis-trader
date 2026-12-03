from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class AIReviewer:
    """Analista multi-proveedor sin acceso a Binance ni autoridad de ejecución."""

    PROVIDERS = {
        "openai": {
            "label": "OpenAI",
            "default_model": "gpt-5.6-sol",
            "base_url": "https://api.openai.com/v1",
            "requires_api_key": True,
        },
        "gemini": {
            "label": "Google Gemini",
            "default_model": "gemini-3.5-flash",
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "requires_api_key": True,
        },
        "anthropic": {
            "label": "Anthropic Claude",
            "default_model": "claude-sonnet-4-6",
            "base_url": "https://api.anthropic.com/v1",
            "requires_api_key": True,
        },
        "openai_compatible": {
            "label": "Compatible con OpenAI",
            "default_model": "",
            "base_url": "",
            "requires_api_key": True,
        },
        "ollama": {
            "label": "Ollama local",
            "default_model": "gemma3",
            "base_url": "http://127.0.0.1:11434",
            "requires_api_key": False,
        },
    }

    SYSTEM_PROMPT = (
        "Eres un revisor de riesgo de un robot educativo de futuros. "
        "Analiza únicamente los datos entregados. No predigas con certeza, no prometas "
        "rentabilidad y no emitas órdenes. Revisa contradicciones, datos faltantes, "
        "volatilidad y coherencia entre señal, stop y objetivo. APOYA significa que la "
        "señal es internamente coherente, no que será rentable. Responde en español y "
        "devuelve solamente JSON válido con verdict, summary, risks y checks."
    )

    SCHEMA = {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["APOYA", "CUESTIONA", "NEUTRAL"]},
            "summary": {"type": "string"},
            "risks": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
            "checks": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
        },
        "required": ["verdict", "summary", "risks", "checks"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        api_key: str = "",
        model: str = "gpt-5.6-sol",
        provider: str = "openai",
        base_url: str = "",
    ):
        self._lock = threading.RLock()
        self.provider = "openai"
        self.api_key = ""
        self.model = ""
        self.base_url = ""
        if api_key or provider == "ollama":
            self.configure(provider, api_key, model, base_url)
        else:
            self.model = model or self.PROVIDERS["openai"]["default_model"]
            self.base_url = self.PROVIDERS["openai"]["base_url"]

    @classmethod
    def provider_catalog(cls) -> list[dict[str, Any]]:
        return [
            {
                "id": provider,
                "label": config["label"],
                "default_model": config["default_model"],
                "default_base_url": config["base_url"],
                "requires_api_key": config["requires_api_key"],
            }
            for provider, config in cls.PROVIDERS.items()
        ]

    @property
    def configured(self) -> bool:
        with self._lock:
            config = self.PROVIDERS[self.provider]
            return bool(
                self.model
                and self.base_url
                and (self.api_key or not config["requires_api_key"])
            )

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configured": self.configured,
                "provider": self.provider,
                "provider_label": self.PROVIDERS[self.provider]["label"],
                "model": self.model,
                "base_url": self.base_url,
                "requires_api_key": self.PROVIDERS[self.provider]["requires_api_key"],
                "credentials_persisted": False,
                "authority": "ADVISORY_ONLY",
                "providers": self.provider_catalog(),
            }

    def configure(
        self,
        provider: str,
        api_key: str,
        model: str,
        base_url: str = "",
    ) -> dict[str, Any]:
        provider = str(provider).strip().lower()
        if provider not in self.PROVIDERS:
            raise ValueError("Proveedor de IA no admitido")
        defaults = self.PROVIDERS[provider]
        model = str(model or defaults["default_model"]).strip()
        api_key = str(api_key).strip()
        normalized_url = self._validated_base_url(
            provider,
            str(base_url or defaults["base_url"]).strip(),
        )
        if not model or len(model) > 160:
            raise ValueError("Escribe un identificador de modelo válido")
        if defaults["requires_api_key"] and not api_key:
            raise ValueError(f"Falta la API Key de {defaults['label']}")
        if len(api_key) > 1000:
            raise ValueError("La API Key es demasiado larga")
        with self._lock:
            self.provider = provider
            self.api_key = api_key
            self.model = model
            self.base_url = normalized_url
        return self.status()

    def clear(self) -> dict[str, Any]:
        with self._lock:
            self.api_key = ""
            self.provider = "openai"
            self.model = self.PROVIDERS["openai"]["default_model"]
            self.base_url = self.PROVIDERS["openai"]["base_url"]
        return self.status()

    @staticmethod
    def _validated_base_url(provider: str, value: str) -> str:
        if not value:
            raise ValueError("Falta la URL base del proveedor")
        if len(value) > 500 or "@" in value:
            raise ValueError("URL base de IA inválida")
        parsed = urllib.parse.urlsplit(value)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("La URL base no puede contener credenciales, query ni fragmento")
        if provider == "ollama":
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("Ollama solo puede conectarse por HTTP al equipo local")
        elif parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("El proveedor remoto requiere una URL HTTPS válida")
        return value.rstrip("/")

    def review(self, context: dict) -> dict:
        with self._lock:
            if not self.configured:
                raise RuntimeError("La revisión IA no está configurada desde el dashboard.")
            provider = self.provider
            api_key = self.api_key
            model = self.model
            base_url = self.base_url
        context_text = json.dumps(context, ensure_ascii=False)
        if provider == "openai":
            text = self._openai(api_key, model, base_url, context_text)
        elif provider == "gemini":
            text = self._gemini(api_key, model, base_url, context_text)
        elif provider == "anthropic":
            text = self._anthropic(api_key, model, base_url, context_text)
        elif provider == "openai_compatible":
            text = self._openai_compatible(api_key, model, base_url, context_text)
        else:
            text = self._ollama(model, base_url, context_text)
        review = self._parse_review(text)
        review.update(
            {
                "model": model,
                "provider": provider,
                "provider_label": self.PROVIDERS[provider]["label"],
                "advisory_only": True,
            }
        )
        return review

    def _request(
        self,
        url: str,
        payload: dict,
        headers: dict[str, str],
        provider_label: str,
    ) -> dict:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Aegis-Trader/0.3",
                **headers,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:2000]
            raise RuntimeError(f"{provider_label} respondió {error.code}: {detail}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(
                f"No fue posible conectar con {provider_label}: {error.reason}"
            ) from error
        except (TimeoutError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Respuesta inválida o tardía de {provider_label}") from error

    def _openai(self, api_key: str, model: str, base_url: str, context: str) -> str:
        result = self._request(
            f"{base_url}/responses",
            {
                "model": model,
                "instructions": self.SYSTEM_PROMPT,
                "input": context,
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "trade_risk_review",
                        "strict": True,
                        "schema": self.SCHEMA,
                    }
                },
            },
            {"Authorization": f"Bearer {api_key}"},
            "OpenAI",
        )
        try:
            return next(
                part["text"]
                for item in result["output"]
                for part in item.get("content", [])
                if part.get("type") == "output_text"
            )
        except (KeyError, StopIteration, TypeError) as error:
            raise RuntimeError("OpenAI no devolvió texto estructurado") from error

    def _gemini(self, api_key: str, model: str, base_url: str, context: str) -> str:
        safe_model = urllib.parse.quote(model, safe="-_.")
        result = self._request(
            f"{base_url}/models/{safe_model}:generateContent",
            {
                "systemInstruction": {"parts": [{"text": self.SYSTEM_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": context}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            },
            {"x-goog-api-key": api_key},
            "Google Gemini",
        )
        try:
            return "".join(
                part.get("text", "")
                for part in result["candidates"][0]["content"]["parts"]
            )
        except (KeyError, IndexError, TypeError) as error:
            raise RuntimeError("Gemini no devolvió una revisión utilizable") from error

    def _anthropic(self, api_key: str, model: str, base_url: str, context: str) -> str:
        result = self._request(
            f"{base_url}/messages",
            {
                "model": model,
                "max_tokens": 1000,
                "system": self.SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": context}],
            },
            {"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            "Anthropic",
        )
        try:
            return "".join(
                item.get("text", "")
                for item in result["content"]
                if item.get("type") == "text"
            )
        except (KeyError, TypeError) as error:
            raise RuntimeError("Anthropic no devolvió una revisión utilizable") from error

    def _openai_compatible(
        self,
        api_key: str,
        model: str,
        base_url: str,
        context: str,
    ) -> str:
        result = self._request(
            f"{base_url}/chat/completions",
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": self.SYSTEM_PROMPT},
                    {"role": "user", "content": context},
                ],
                "response_format": {"type": "json_object"},
                "stream": False,
            },
            {"Authorization": f"Bearer {api_key}"},
            "proveedor compatible",
        )
        try:
            content = result["choices"][0]["message"]["content"]
            if isinstance(content, list):
                return "".join(
                    str(part.get("text", "")) for part in content if isinstance(part, dict)
                )
            return str(content)
        except (KeyError, IndexError, TypeError) as error:
            raise RuntimeError("El proveedor compatible no devolvió texto") from error

    def _ollama(self, model: str, base_url: str, context: str) -> str:
        result = self._request(
            f"{base_url}/api/generate",
            {
                "model": model,
                "system": self.SYSTEM_PROMPT,
                "prompt": context,
                "stream": False,
                "format": self.SCHEMA,
            },
            {},
            "Ollama local",
        )
        try:
            return str(result["response"])
        except KeyError as error:
            raise RuntimeError("Ollama no devolvió texto") from error

    @classmethod
    def _parse_review(cls, text: str) -> dict:
        cleaned = str(text).strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.removeprefix("```json").removeprefix("```")
            cleaned = cleaned.removesuffix("```").strip()
        try:
            review = json.loads(cleaned)
        except (TypeError, json.JSONDecodeError) as error:
            raise RuntimeError("La IA no devolvió JSON válido") from error
        if not isinstance(review, dict):
            raise RuntimeError("La revisión IA debe ser un objeto JSON")
        if review.get("verdict") not in {"APOYA", "CUESTIONA", "NEUTRAL"}:
            raise RuntimeError("La IA devolvió un veredicto inválido")
        if not isinstance(review.get("summary"), str) or not review["summary"].strip():
            raise RuntimeError("La IA no devolvió un resumen válido")
        for key in ("risks", "checks"):
            values = review.get(key)
            if (
                not isinstance(values, list)
                or len(values) > 4
                or any(not isinstance(item, str) for item in values)
            ):
                raise RuntimeError(f"La IA devolvió {key} con formato inválido")
        return {
            "verdict": review["verdict"],
            "summary": review["summary"][:2000],
            "risks": [item[:500] for item in review["risks"]],
            "checks": [item[:500] for item in review["checks"]],
        }
