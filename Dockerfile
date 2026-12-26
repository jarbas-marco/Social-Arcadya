# O painel e o trabalhador usam a mesma imagem, com comandos diferentes. A porta de mídia tem a dela.
FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS limpa

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

# Porta de mídia, a única que vai para a internet: um arquivo e um servidor HTTP. Sem o painel e sem /dados.
FROM limpa AS midia
COPY requirements-midia.txt /porta/
RUN pip install --require-hashes -r /porta/requirements-midia.txt \
    && pip uninstall --yes --root-user-action=ignore pip \
    && groupadd --gid 10001 social \
    && useradd --uid 10001 --gid social --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin social \
    && install -d -o social -g social -m 0700 /saida
COPY app/porta_midia.py /porta/
RUN chmod -R a+rX /porta
USER social
EXPOSE 3148
CMD ["python", "-m", "uvicorn", "porta_midia:application", "--app-dir", "/porta", "--interface", "asgi3", "--lifespan", "off", "--ws", "none", "--host", "0.0.0.0", "--port", "3148", "--no-access-log", "--no-proxy-headers", "--no-server-header", "--no-date-header", "--log-level", "critical", "--limit-concurrency", "32", "--timeout-keep-alive", "5"]

FROM limpa AS base

# ffmpeg tira a capa dos vídeos usados em anúncio.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /social
COPY requirements.txt ./
RUN pip install --require-hashes -r requirements.txt

RUN groupadd --gid 10001 social \
    && useradd --uid 10001 --gid social --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin social \
    && install -d -o social -g social -m 0700 /dados /saida

COPY LICENSE LICENCAS-DE-TERCEIROS.md pyproject.toml ./
COPY app ./app
COPY demo ./demo
# O checkout pode ter vindo com permissão restrita (umask 077); o usuário sem root precisa ler.
RUN chmod -R a+rX /social

ENV SOCIAL_DATA_DIR=/dados

# Bateria de testes: docker build --target testes .
FROM base AS testes
COPY requirements-dev.txt ./
RUN pip install --require-hashes -r requirements-dev.txt
COPY tests ./tests
# Os testes conferem se os guias citam telas, portas, arquivos e comandos que existem.
COPY *.md ./
COPY docs ./docs
COPY ops ./ops
COPY compose.yaml requirements-midia.txt ./
RUN chmod -R a+rX /social
USER social
RUN python -m pytest -q -p no:cacheprovider

FROM base AS final
# O painel não instala nada depois de pronto; sem o pip, os avisos de segurança dele não valem aqui.
RUN pip uninstall --yes --root-user-action=ignore pip
USER social
VOLUME /dados
EXPOSE 3147
CMD ["sh", "-c", "python -m app.cli iniciar && exec python -m uvicorn app.asgi:application --interface asgi3 --lifespan off --ws none --host 0.0.0.0 --port 3147 --no-access-log --no-proxy-headers --no-server-header --log-level warning --limit-concurrency 100"]
