FROM python:3.15.3-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Fixed IDs: the files in the data volume belong to them, whatever a newer base image would pick.
RUN addgroup --system --gid 101 app && \
    adduser --system --uid 100 --ingroup app --home /app --no-create-home app && \
    install -d -o app -g app /app/data

# Only what the apps need at runtime. The code stays owned by root, so they cannot change it.
COPY --chmod=755 docker/entrypoint.sh ./docker/entrypoint.sh
COPY css ./css
COPY js ./js
COPY sites ./sites
COPY app ./app
# Git writes files that only their owner can read if the umask of the deploying shell says so.
RUN chmod -R a+rX css js sites app

USER app

EXPOSE 8080 8081 8082

ENTRYPOINT ["/app/docker/entrypoint.sh"]
