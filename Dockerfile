FROM python:3.11.15-alpine3.22

WORKDIR /app

# Update and upgrade Alpine OS packages
RUN apk update && apk upgrade --no-cache

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

RUN chmod +x build.sh

CMD ["/bin/sh", "./build.sh"]
