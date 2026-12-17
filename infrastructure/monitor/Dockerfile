# Read-only campaign monitor using the Google Cloud CLI.
FROM gcr.io/google.com/cloudsdktool/google-cloud-cli:slim
WORKDIR /app
COPY monitor.py /app/monitor.py
ENTRYPOINT ["python3", "/app/monitor.py", "watch"]
