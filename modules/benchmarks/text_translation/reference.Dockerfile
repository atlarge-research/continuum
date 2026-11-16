FROM redplanet00/continuum-text-translation-publisher@sha256:131c660632302a286541d4d7c1e5e313751eae0d260a59d7929899af3c0a010f AS corpus
FROM redplanet00/continuum-text-translation-subscriber@sha256:183227758afcf34482871ef704ffc6c26d2a3f616bab2b9cd2b9f8618f41d821 AS reference
COPY --from=corpus /opt/continuum/text-translation/publisher/crime_and_punishment.txt /tmp/corpus
COPY reference.py /tmp/reference.py
RUN --network=none python3 /tmp/reference.py
FROM scratch
COPY --from=reference /tmp/reference.json /reference.json
