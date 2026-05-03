#!/usr/bin/env python3
"""
Run this once locally to generate gmail-token.json.
Requires credentials.json from Google Cloud Console.
"""

from google_auth_oauthlib.flow import InstalledAppFlow


SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

flow = InstalledAppFlow.from_client_secrets_file("scripts/credentials.json", SCOPES)
creds = flow.run_local_server(port=0)

with open(".secrets/gmail-token.json", "w") as f:
    f.write(creds.to_json())

print("✅ gmail-token.json written. Upload to Kubernetes:")
print()
print("kubectl create secret generic bank-analyser-secrets \\")
print("  --from-literal=anthropic-api-key=sk-... \\")
print("  --from-literal=activobank-sender=extratos@activobank.pt \\")
print("  --from-file=gmail-token.json=./gmail-token.json \\")
print("  -n bank-analyser")
