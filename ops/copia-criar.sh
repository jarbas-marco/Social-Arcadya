#!/bin/sh
# Cópia de segurança do Social num arquivo só, com o painel ligado.
# Uso: sh ops/copia-criar.sh [arquivo]
set -eu
umask 077
# SOCIAL_IDIOMA=en no ambiente ou no .env: as mensagens saem em inglês.
idioma=${SOCIAL_IDIOMA:-$(sed -n 's/^SOCIAL_IDIOMA=//p' "$(dirname "$0")/../.env" 2>/dev/null | tail -n 1)}
diz() { if [ "$idioma" = en ]; then printf '%s' "$2"; else printf '%s' "$1"; fi >&2; }
fala() { diz "$1" "$2"; echo >&2; }
destino=${1:-social-$(date +%Y-%m-%d-%H%M).copia}
[ ! -e "$destino" ] || { fala "Já existe um arquivo chamado $destino. Escolha outro nome." "There's already a file called $destino. Choose another name."; exit 1; }
case $destino in /*) ;; *) destino=$PWD/$destino ;; esac
cd "$(dirname "$0")/.."

fala "A cópia leva as chaves das suas contas. Quem abrir este arquivo publica e gasta por você." \
  "The backup carries the keys to your accounts. Whoever opens this file can publish and spend as you."
diz 'Crie uma senha para ela (10 letras ou mais; Enter deixa sem senha): ' 'Create a password for it (10 or more characters; press Enter for none): '
trap 'stty echo 2>/dev/null || true' EXIT INT TERM
stty -echo 2>/dev/null || true
IFS= read -r senha || true
echo >&2
if [ -n "$senha" ]; then
  diz 'Repita a senha: ' 'Type the password again: '
  IFS= read -r outra || true
  echo >&2
  [ "$senha" = "$outra" ] || { fala "As senhas não são iguais. Nada foi feito." "The passwords don't match. Nothing was done."; exit 1; }
fi
stty echo 2>/dev/null || true

if printf '%s\n' "$senha" | docker compose exec -T painel python -m app.cli copia-criar > "$destino.parcial"; then
  mv "$destino.parcial" "$destino"
  fala "Guardada em $destino" "Saved in $destino"
  if [ -n "$senha" ]; then
    fala "Sem a senha, ninguém abre esta cópia. Nem você: anote." "Without the password, nobody can open this backup, not even you. Write it down."
  else
    fala "SEM SENHA: guarde num lugar só seu." "NO PASSWORD: keep it somewhere only you can get to."
  fi
  fala "O arquivo .env fica fora da cópia. Se você tem um, guarde junto." "The .env file isn't in the backup. If you have one, keep them together."
else
  rm -f "$destino.parcial"
  exit 1
fi
