import io
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import (
    BlobSasPermissions,
    BlobServiceClient,
    ContentSettings,
    generate_blob_sas,
)
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.utils import secure_filename

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-in-production")

CONN_STR = os.getenv("AZURE_STORAGE_CONNECTION_STRING")
CONTAINER_NAME = os.getenv("AZURE_BLOB_CONTAINER", "uploaded-files")
SAS_EXPIRY_MINUTES = int(os.getenv("SAS_EXPIRY_MINUTES", "60"))

if not CONN_STR:
    raise RuntimeError("Missing AZURE_STORAGE_CONNECTION_STRING in .env")

blob_service_client = BlobServiceClient.from_connection_string(CONN_STR)
container_client = blob_service_client.get_container_client(CONTAINER_NAME)

try:
    container_client.create_container()
except Exception:
    pass


def _parse_account_credentials(conn_str: str) -> tuple[str, str]:
    parts = dict(item.split("=", 1) for item in conn_str.split(";") if "=" in item)
    account_name = parts.get("AccountName", "")
    account_key = parts.get("AccountKey", "")
    if not account_name or not account_key:
        raise ValueError("Connection string must contain AccountName and AccountKey for SAS generation.")
    return account_name, account_key


ACCOUNT_NAME, ACCOUNT_KEY = _parse_account_credentials(CONN_STR)


@app.route("/")
def index():
    return render_template(
        "index.html",
        container_name=CONTAINER_NAME,
        expiry_minutes=SAS_EXPIRY_MINUTES,
    )


@app.route("/api/files", methods=["GET"])
def list_files():
    search = request.args.get("search", "").strip().lower()
    files = []
    for blob in container_client.list_blobs(include=["metadata"]):
        if search and search not in blob.name.lower():
            continue
        files.append({
            "name": blob.name,
            "size": blob.size,
            "last_modified": blob.last_modified.isoformat() if blob.last_modified else "",
            "content_type": (
                blob.content_settings.content_type
                if blob.content_settings
                else "application/octet-stream"
            ),
            "metadata": blob.metadata or {},
        })
    return jsonify({"files": files})


@app.route("/api/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"error": "No file part in request."}), 400

    uploaded = request.files["file"]
    if not uploaded or uploaded.filename == "":
        return jsonify({"error": "No file selected."}), 400

    filename = secure_filename(uploaded.filename)
    if not filename:
        return jsonify({"error": "Invalid file name."}), 400

    note = request.form.get("note", "").strip()
    metadata = {"note": note} if note else None
    content_type = uploaded.mimetype or "application/octet-stream"

    blob_client = container_client.get_blob_client(filename)
    blob_client.upload_blob(uploaded.stream, overwrite=True, metadata=metadata)
    blob_client.set_http_headers(ContentSettings(content_type=content_type))

    return jsonify({"message": f"Uploaded '{filename}' successfully.", "filename": filename}), 201


@app.route("/api/download/<path:filename>", methods=["GET"])
def download_file(filename: str):
    safe_name = secure_filename(filename)
    blob_client = container_client.get_blob_client(safe_name)
    try:
        stream = blob_client.download_blob()
        data = stream.readall()
        content_type = (
            stream.properties.content_settings.content_type
            if stream.properties and stream.properties.content_settings
            else "application/octet-stream"
        )
        return send_file(
            io.BytesIO(data),
            mimetype=content_type,
            as_attachment=True,
            download_name=safe_name,
        )
    except ResourceNotFoundError:
        return jsonify({"error": "File not found."}), 404


@app.route("/api/delete/<path:filename>", methods=["DELETE"])
def delete_file(filename: str):
    safe_name = secure_filename(filename)
    blob_client = container_client.get_blob_client(safe_name)
    try:
        blob_client.delete_blob()
        return jsonify({"message": f"Deleted '{safe_name}'."})
    except ResourceNotFoundError:
        return jsonify({"error": "File not found."}), 404


@app.route("/api/share/<path:filename>", methods=["GET"])
def generate_share_link(filename: str):
    safe_name = secure_filename(filename)
    minutes = request.args.get("minutes", default=SAS_EXPIRY_MINUTES, type=int)
    minutes = max(1, min(minutes, 1440))

    blob_client = container_client.get_blob_client(safe_name)
    try:
        blob_client.get_blob_properties()
    except ResourceNotFoundError:
        return jsonify({"error": "File not found."}), 404

    expiry_time = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    sas_token = generate_blob_sas(
        account_name=ACCOUNT_NAME,
        container_name=CONTAINER_NAME,
        blob_name=safe_name,
        account_key=ACCOUNT_KEY,
        permission=BlobSasPermissions(read=True),
        expiry=expiry_time,
    )
    encoded_blob = quote(safe_name)
    sas_url = f"https://{ACCOUNT_NAME}.blob.core.windows.net/{CONTAINER_NAME}/{encoded_blob}?{sas_token}"
    return jsonify({
        "filename": safe_name,
        "sas_url": sas_url,
        "expires_at": expiry_time.isoformat(),
        "expires_in_minutes": minutes,
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    app.run(host="127.0.0.1", port=port, debug=False)