# Licenças de terceiros

O Social Arcadya é distribuído sob a [AGPL-3.0](LICENSE). Este repositório não inclui arquivo de fonte, foto de outra pessoa nem código de outras bibliotecas. As dependências são baixadas na hora de montar as imagens, no seu computador; as do PyPI, com versão e hash travados nos arquivos `requirements`.

Conferido em 24/12/2026 contra o que está instalado nas duas imagens.

## Dependências em uso

| Pacote | Licença |
|---|---|
| Flask, Jinja2, Werkzeug, MarkupSafe, click, itsdangerous | BSD-3-Clause |
| blinker | MIT |
| uvicorn | BSD-3-Clause |
| h11 | MIT |
| requests | Apache-2.0 |
| urllib3, charset-normalizer | MIT |
| idna | BSD-3-Clause |
| certifi | MPL-2.0 |
| Pillow | HPND (MIT-CMU) |
| python-dotenv | BSD-3-Clause |
| cryptography | Apache-2.0 ou BSD-3-Clause |
| cffi | MIT-0 |
| pycparser | BSD-3-Clause |

Só nos testes: pytest, pluggy e iniconfig (MIT), packaging (Apache-2.0 ou BSD-2-Clause), Pygments (BSD-2-Clause) e lxml (BSD-3-Clause).

## Dentro das imagens

| Imagem | O que traz |
|---|---|
| Painel e trabalhador | Python 3.12 (PSF-2.0), Debian 13, as bibliotecas da tabela, o ffmpeg do Debian e as fontes DejaVu |
| Porta de mídia | Python 3.12 (PSF-2.0), Debian 13, uvicorn, h11, click e o pip (MIT) |

- **ffmpeg 7.1**, montado pelo Debian sob GPL-2.0 ou posterior, com x264, x265 e outras bibliotecas. O painel o chama como programa separado.
- **Fontes DejaVu** (licença livre do Bitstream Vera; as mudanças do DejaVu são de domínio público). Vêm junto com o ffmpeg. As telas não usam: elas pedem as fontes do seu sistema.
- Cada pacote do Debian guarda a própria licença em `/usr/share/doc/<pacote>/copyright`, dentro da imagem.

## Imagens da demonstração

As fotos e os vídeos de `demo/midia` e `demo/midia-en` foram gerados por IA para este projeto, sem pessoa nem marca real. As letras foram compostas com Fraunces e Figtree, fontes sob a [OFL-1.1](https://openfontlicense.org/). Os arquivos das fontes não estão aqui.

## Catálogo de redes

`app/data/redes_postiz_v2_26_0.json` foi escrito para este projeto. Ele reúne limites e nomes de campo públicos das redes e do [Postiz](https://github.com/gitroomhq/postiz-app) v2.26.0, que também é AGPL-3.0. Nenhum código do Postiz é distribuído aqui.

## Ícones

Os ícones de linha das telas seguem os traços do Feather e do Lucide.

**Feather**, licença MIT. Copyright (c) 2013-2023 Cole Bemis.

> Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

**Lucide**, licença ISC. Copyright (c) 2026 Lucide Icons and Contributors.

> Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee is hereby granted, provided that the above copyright notice and this permission notice appear in all copies.
>
> THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

## Marcas

Instagram, Facebook, Threads, TikTok, YouTube, LinkedIn, Pinterest, X, Kwai, Google e Meta são marcas de seus donos. Os símbolos aparecem só para indicar a rede, desenhados de forma simplificada, sem vínculo ou endosso.
