"""Criptografia autenticada AES-256-GCM em repouso para tokens de contas nativas."""
from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENC_PREFIX = "enc:v1:"
NONCE_BYTES = 12
TAG_BYTES = 16
KEY_BYTES = 32


class CriptoErro(RuntimeError):
    """Erro seguro de criptografia (nunca expõe chave, nonce ou texto claro)."""


def validar_chave_aes256(key: bytes) -> bytes:
    """Valida chave AES-256 (exatamente 32 bytes)."""
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise CriptoErro("Chave AES-256 inválida.")
    return bytes(key)


def montar_aad_conta(conta_id: int, provedor: str) -> bytes:
    """Vincula o texto cifrado à conta e provedor para impedir transplante entre registros."""
    if not isinstance(provedor, str) or not provedor.strip():
        raise CriptoErro("Provedor inválido para AAD.")
    return f"social-arcadya:v1:conta:{int(conta_id)}:provedor:{provedor.strip()}".encode("utf-8")


def cifrar_segredo(plaintext: str, key: bytes, *, aad: str | bytes = b"") -> str:
    """Cifra string sensível com AES-256-GCM (nonce aleatório 12B) -> `enc:v1:<b64url>`."""
    chave = validar_chave_aes256(key)
    if not isinstance(plaintext, str) or not plaintext:
        raise CriptoErro("Segredo vazio ou inválido para cifragem.")
    aad_bytes = aad.encode("utf-8") if isinstance(aad, str) else bytes(aad)
    nonce = os.urandom(NONCE_BYTES)
    try:
        ciphertext = AESGCM(chave).encrypt(nonce, plaintext.encode("utf-8"), aad_bytes)
    except Exception:
        raise CriptoErro("Falha ao cifrar credencial.") from None
    payload = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return ENC_PREFIX + payload


def decifrar_segredo(token_enc: str, key: bytes, *, aad: str | bytes = b"") -> str:
    """Decifra e autentica `enc:v1:<b64url>` com AES-256-GCM e AAD obrigatório."""
    chave = validar_chave_aes256(key)
    if not isinstance(token_enc, str) or not token_enc.startswith(ENC_PREFIX):
        raise CriptoErro("Formato de credencial cifrada inválido.")
    body = token_enc[len(ENC_PREFIX):]
    if not body:
        raise CriptoErro("Credencial cifrada vazia.")
    try:
        raw = base64.urlsafe_b64decode(body.encode("ascii"))
    except (ValueError, UnicodeEncodeError, binascii.Error):
        raise CriptoErro("Codificação da credencial cifrada inválida.") from None
    if len(raw) < NONCE_BYTES + TAG_BYTES + 1:
        raise CriptoErro("Credencial cifrada truncada.")
    nonce = raw[:NONCE_BYTES]
    ciphertext = raw[NONCE_BYTES:]
    aad_bytes = aad.encode("utf-8") if isinstance(aad, str) else bytes(aad)
    try:
        plain_bytes = AESGCM(chave).decrypt(nonce, ciphertext, aad_bytes)
        return plain_bytes.decode("utf-8")
    except (InvalidTag, UnicodeDecodeError, ValueError):
        raise CriptoErro("Falha ao autenticar ou decifrar credencial armazenada.") from None
