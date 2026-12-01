import os
import urllib.request
import json

key = os.getenv('RENDER_API_KEY', '')
url = f"https://api.render.com/v1/services/{os.getenv('RENDER_SERVICE_ID', 'srv-dbq8fck9v7es73bcaab0')}/deploys"

payload = json.dumps({"clearCache": "do_not_clear"}).encode('utf-8')
headers = {
    'Authorization': f'Bearer {key}',
    'Accept': 'application/json',
    'Content-Type': 'application/json'
}

req = urllib.request.Request(url, data=payload, headers=headers, method='POST')
with urllib.request.urlopen(req) as resp:
    data = json.loads(resp.read().decode('utf-8'))
    print("New Deploy Triggered:", data)
