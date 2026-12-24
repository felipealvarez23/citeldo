FROM mcr.microsoft.com/playwright/python:v1.56.0-noble

WORKDIR /var/task
COPY extractor/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY extractor/ ./extractor/

ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "awslambdaric"]
CMD ["extractor.extraer.lambda_handler"]
