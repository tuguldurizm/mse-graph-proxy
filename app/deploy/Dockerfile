# All-in-one image: Neo4j + scraper pipeline + web app in one container.
# Build context = repository root:  docker build -f deploy/Dockerfile .
FROM python:3.13-slim

# Everything runs as the unprivileged user "app", never as root. It owns what is written at run
# time: /app (the scrape cache in data/raw and other data files), /data, /logs and the bundled
# Neo4j (start.sh edits its conf/, the server writes data/ and logs/).
RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app --home-dir /app app

# Java runtime and Neo4j server, copied from the official Neo4j image.
COPY --from=neo4j:5.26-community /opt/java/openjdk /opt/java/openjdk
COPY --chown=app:app --from=neo4j:5.26-community /var/lib/neo4j /var/lib/neo4j
ENV JAVA_HOME=/opt/java/openjdk \
    NEO4J_HOME=/var/lib/neo4j \
    PATH=/var/lib/neo4j/bin:/opt/java/openjdk/bin:$PATH \
    PYTHONUNBUFFERED=1
RUN mkdir -p /data /logs /app/data && chown app:app /data /logs /app /app/data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=app:app mse_graph ./mse_graph
COPY --chown=app:app data/sample ./data/sample
COPY --chown=app:app data/manual ./data/manual
# the MCS Group dataset: groups.curated_score checks the detected groups against it (#28)
COPY --chown=app:app data/mcs/graph ./data/mcs/graph
COPY --chown=app:app data/discovery ./data/discovery
# hand decisions on identities (#37, #6) and the nominee holders list (#39)
COPY --chown=app:app data/overrides ./data/overrides
COPY --chown=app:app data/reference ./data/reference
COPY deploy/start.sh /start.sh

USER app
CMD ["/bin/bash", "/start.sh"]
