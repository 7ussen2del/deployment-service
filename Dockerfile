FROM python:3.11.15-alpine3.22

WORKDIR /app

RUN apk upgrade --no-cache --available
RUN apk add --no-cache git

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir -r requirements.txt \
    && rm -rf /usr/local/lib/python3.11/ensurepip \
    && (find / -xdev \( -name '*.spdx.json' -o -name '*.spdx' -o -name '*.cdx.json' \
         -o -name 'setuptools-70*' \) -not -path '/proc/*' -print -exec rm -rf {} + 2>/dev/null || true)

COPY . .

RUN chmod +x build.sh

CMD ["/bin/sh", "./build.sh"]
