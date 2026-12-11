FROM python:3.14-slim@sha256:a2b82f3c48559aa0a8446d9af49826b6e2b2016f4cd2afabfe6013ec53729170
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pcintel ./pcintel
COPY migrations ./migrations
COPY alembic.ini ./
COPY licenses ./licenses
COPY LICENSE THIRD_PARTY_NOTICES.md ./
RUN useradd --create-home --uid 10001 pcintel && mkdir -p /app/data && chown pcintel:pcintel /app/data
USER pcintel
CMD ["python", "-m", "pcintel", "bot"]

