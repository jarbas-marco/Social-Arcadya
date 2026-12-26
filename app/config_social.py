"""Aplicativo da Meta (Unified Login) e verificação de domínio do TikTok. Nunca devolve credencial à tela."""
import json
import os
import re
import secrets
import tempfile
from pathlib import Path

NATIVE_PROVIDERS = ('instagram-unified',)
VALUE = re.compile(r'^[A-Za-z0-9._-]{1,512}$')
DIGITS = re.compile(r'^\d{1,64}$')
PLACEHOLDER_VALUES = frozenset({'undefined', 'null', 'none', 'fake', 'placeholder', 'test', 'changeme'})


def _atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp): os.unlink(temp)


def salvar_aplicativo_nativo(provider, app_id, secret, config_id, base_dir):
    """Salva credenciais de provedor nativo (ex.: instagram-unified com config_id) em arquivo 0600."""
    target_dir = Path(base_dir)
    if provider not in NATIVE_PROVIDERS:
        raise ValueError('Provedor nativo não suportado.')
    if not isinstance(app_id, str) or not isinstance(secret, str) or not VALUE.fullmatch(app_id) or not VALUE.fullmatch(secret):
        raise ValueError('ID ou segredo do aplicativo inválido.')
    if app_id.lower() in PLACEHOLDER_VALUES or secret.lower() in PLACEHOLDER_VALUES:
        raise ValueError('Credencial do aplicativo inválida.')
    if not isinstance(config_id, str) or not DIGITS.fullmatch(config_id.strip()):
        raise ValueError('Configuration ID (config_id) inválido; informe apenas dígitos.')
    payload = {
        'revision': secrets.token_hex(16),
        'app_id': app_id.strip(),
        'secret': secret.strip(),
        'config_id': config_id.strip(),
    }
    _atomic(target_dir / (provider + '.json'), json.dumps(payload))


def carregar_aplicativo_nativo(provider, base_dir):
    """Lê credenciais de provedor nativo apenas no servidor (nunca expor na UI)."""
    if provider not in NATIVE_PROVIDERS:
        return None
    target_dir = Path(base_dir)
    path = target_dir / (provider + '.json')
    try:
        st = path.stat()
        if st.st_mode & 0o077:
            return None
        staged = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(staged, dict):
            return None
        app_id = staged.get('app_id')
        secret = staged.get('secret')
        config_id = staged.get('config_id')
        revision = staged.get('revision')
        if (
            isinstance(app_id, str) and VALUE.fullmatch(app_id)
            and isinstance(secret, str) and VALUE.fullmatch(secret)
            and isinstance(config_id, str) and DIGITS.fullmatch(config_id)
            and isinstance(revision, str) and bool(revision)
        ):
            return {
                'app_id': app_id,
                'secret': secret,
                'config_id': config_id,
                'revision': revision,
            }
    except (OSError, ValueError, TypeError):
        pass
    return None


def status_aplicativos_nativos(base_dir):
    """Retorna somente estado booleano (sem segredos) dos provedores nativos."""
    result = {}
    for provider in NATIVE_PROVIDERS:
        cfg = carregar_aplicativo_nativo(provider, base_dir=base_dir)
        configured = cfg is not None
        result[provider] = {
            'configured': configured,
            'pending': False,
            'applied': configured,
            'native': True,
        }
    return result


# Alguns consoles oferecem verificação de prefixo por arquivo de texto em vez de DNS.
# Somente o documento público do TikTok, nunca HTML nem arquivos da conta.
ASSINATURA = re.compile(r'tiktok[A-Za-z0-9_-]{4,96}\.txt',re.IGNORECASE|re.ASCII)

def salvar_verificacao(nome,data,base_dir):
    target_dir = Path(base_dir)
    if not isinstance(nome,str) or not ASSINATURA.fullmatch(nome) or not isinstance(data,bytes) or not 1<=len(data)<=1024:
        raise ValueError('Arquivo inválido')
    try: texto=data.decode('ascii')
    except UnicodeError: raise ValueError('Texto inválido') from None
    if not re.fullmatch(r'[A-Za-z0-9_:=./+ -]{4,1022}(?:\r?\n)?',texto):
        raise ValueError('Assinatura inválida')
    _atomic(target_dir/'verificacao-dominio.json',json.dumps({'nome':nome,'texto':texto}))

def verificacao(base_dir):
    target_dir = Path(base_dir)
    try:
        doc=json.loads((target_dir/'verificacao-dominio.json').read_text())
        if ASSINATURA.fullmatch(doc['nome']) and isinstance(doc['texto'],str):
            return doc['nome'],doc['texto']
    except (OSError,ValueError,TypeError,KeyError): pass
    return None,None
