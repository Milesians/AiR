FROM python:3.13-slim-trixie

ARG OCR_VERSION=v1.14.8
ARG TARGETARCH=amd64

# 设置时区为东八区
ENV TZ=Asia/Shanghai
RUN ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" >/etc/timezone

# 安装基础依赖（Debian Trixie 自带 Git >= 2.47，满足 OpenCodeReview 要求）
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       tzdata git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'

# 安装 OpenCodeReview (ocr) 单文件二进制
RUN curl -fsSL "https://github.com/alibaba/open-code-review/releases/download/${OCR_VERSION}/opencodereview-linux-${TARGETARCH}" \
    -o /usr/local/bin/ocr \
    && chmod +x /usr/local/bin/ocr \
    && ocr --version

# 安装 uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock /app/
COPY air/ /app/air/
COPY rules/ /app/rules/

RUN uv sync --frozen --no-dev \
    && ln -sf /app/.venv/bin/air /usr/local/bin/air

ENV PATH="/app/.venv/bin:${PATH}"
