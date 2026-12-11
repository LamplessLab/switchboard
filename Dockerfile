# syntax=docker/dockerfile:1
# Lampless Switchboard — single-user image.
#
# Keys and the bearer token are read from the environment at runtime; nothing
# secret is baked into any layer. See README.md#deployment for the env contract.

FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY switchboard ./switchboard
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY --from=build /wheels /wheels
RUN python -m pip install --no-cache-dir /wheels/*.whl \
    && rm -rf /wheels
COPY switchboard.yaml ./switchboard.yaml
RUN useradd --create-home --uid 10001 switchboard \
    && mkdir -p /data \
    && chown -R switchboard:switchboard /app /data
USER switchboard
VOLUME ["/data"]
EXPOSE 8000
ENTRYPOINT ["switchboard"]
CMD ["serve", "--config", "switchboard.yaml"]