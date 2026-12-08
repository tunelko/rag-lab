"""Preferences, provider credentials and provider catalogues."""
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from credential_store import CredentialError, CredentialStoreLocked, PROVIDERS as CREDENTIAL_PROVIDERS
import generation_providers
import provider_pricing
import provider_vision
from settings_store import Preferences


class CredentialRequest(BaseModel):
    api_key: str = Field(min_length=8, max_length=8192)


class UnlockRequest(BaseModel):
    passphrase: str = Field(min_length=12, max_length=1024)


def install_routes(router, service, require_local):
    def known(provider):
        if provider not in CREDENTIAL_PROVIDERS:
            raise HTTPException(404, "Proveedor no disponible.")

    @router.get("/api/settings")
    def settings():
        return service.preferences()

    @router.put("/api/settings")
    def save_settings(body: Preferences):
        available = service.ollama_status()
        if body.response_provider == "ollama" and body.response_model and available["connected"] and body.response_model not in available["models"]:
            raise HTTPException(422, "El modelo de respuesta no está instalado en Ollama.")
        if body.multimodal and (body.vision_model not in available["models"] or "vision" not in service.model_capabilities(body.vision_model)):
            raise HTTPException(422, "Selecciona un modelo visual local instalado antes de activar el modo multimodal.")
        if body.response_provider == 'ollama' and body.query_vision_model and (body.query_vision_model not in available['models'] or 'vision' not in service.model_capabilities(body.query_vision_model)):
            raise HTTPException(422, 'Selecciona un modelo visual local instalado para las respuestas con imágenes.')
        if body.response_provider != 'ollama' and body.external_vision_model:
            try:
                generation_providers.require_vision_model(body.response_provider, body.external_vision_model,
                    service.credentials.get(body.response_provider))
            except (CredentialError, generation_providers.ProviderError) as exc:
                raise HTTPException(422, str(exc)) from exc
        return {"settings": service.settings.save(body).model_dump()}

    @router.put("/api/credentials/{provider}")
    def save_credential(provider: str, body: CredentialRequest, request: Request):
        require_local(request)
        known(provider)
        try:
            return {"credentials": service.credentials.set(provider, body.api_key)}
        except CredentialStoreLocked as exc:
            raise HTTPException(409, str(exc)) from exc
        except CredentialError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.delete("/api/credentials/{provider}")
    def delete_credential(provider: str, request: Request):
        require_local(request)
        known(provider)
        return {"credentials": service.credentials.delete(provider)}

    @router.post("/api/credentials/unlock")
    def unlock_credentials(body: UnlockRequest, request: Request):
        require_local(request)
        try:
            return {"credentials": service.credentials.unlock(body.passphrase)}
        except CredentialError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/api/credentials/lock")
    def lock_credentials(request: Request):
        require_local(request)
        service.credentials.lock_store()
        return {"credentials": service.credentials.status()}

    @router.get("/api/providers/{provider}/models")
    def provider_models(provider: str, request: Request):
        require_local(request)
        known(provider)
        try:
            api_key = service.credentials.get(provider)
            models = generation_providers.list_models(provider, api_key)
        except CredentialError as exc:
            raise HTTPException(409, str(exc)) from exc
        except generation_providers.ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc
        limits = {name: limit for name in models if (limit := provider_vision.image_limit(provider, name))}
        return {"provider": provider, "models": models, "vision_models": list(limits), "image_limits": limits}

    @router.get("/api/providers/{provider}/pricing")
    def provider_prices(provider: str, request: Request):
        require_local(request)
        known(provider)
        try:
            return provider_pricing.fetch_pricing(provider)
        except provider_pricing.PricingError as exc:
            raise HTTPException(502, str(exc)) from exc
