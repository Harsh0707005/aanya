"""Puts an Android build on a Google Play TESTING track.

    .venv/bin/python mobile/scripts/play_upload.py app.aab --notes "What changed" [--track internal] [--publish]

Without --publish nothing changes on Play: the build is uploaded into a draft
edit, checked, and thrown away. Production is refused here, and the account it
signs in as (~/.aanya/signing/firebase-service-account.json) has no permission
for it either.
"""
import argparse, json, pathlib, sys, time
import jwt, requests

APP = 'app.aanya.mobile'
API = f'https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{APP}'
KEY = pathlib.Path('~/.aanya/signing/firebase-service-account.json').expanduser()

p = argparse.ArgumentParser()
p.add_argument('bundle', nargs='?'); p.add_argument('--notes', default='')
p.add_argument('--track', default='internal'); p.add_argument('--publish', action='store_true')
a = p.parse_args()
if a.track == 'production': sys.exit('This only releases to testing tracks.')
if len(a.notes) > 500: sys.exit('Release notes can be at most 500 characters.')

acct = json.loads(KEY.read_text()); now = int(time.time())
signed = jwt.encode({'iss': acct['client_email'], 'scope': 'https://www.googleapis.com/auth/androidpublisher',
                     'aud': 'https://oauth2.googleapis.com/token', 'iat': now, 'exp': now + 3000}, acct['private_key'], algorithm='RS256')
s = requests.Session()
s.headers['Authorization'] = 'Bearer ' + requests.post('https://oauth2.googleapis.com/token', timeout=30, data={
    'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': signed}).json()['access_token']

def call(method, url, **kw):
    r = s.request(method, url, timeout=kw.pop('timeout', 60), **kw)
    if not r.ok: sys.exit(f'{method} {url.split("/v3/")[-1]}: {r.status_code} {r.text[:600]}')
    return r.json() if r.text else {}

edit = f"{API}/edits/{call('POST', f'{API}/edits', json={})['id']}"
for t in call('GET', f'{edit}/tracks').get('tracks', []):
    for r in t.get('releases', []): print('now on', t['track'], r.get('versionCodes'), r.get('status'), r.get('name'))
if not a.bundle:
    call('DELETE', edit); sys.exit()
with open(a.bundle, 'rb') as f:
    up = call('POST', edit.replace('/androidpublisher/', '/upload/androidpublisher/', 1) + '/bundles?uploadType=media', data=f,
              headers={'Content-Type': 'application/octet-stream'}, timeout=600)
code = up['versionCode']; print('uploaded build', code)
release = {'versionCodes': [str(code)], 'status': 'completed'}
if a.notes: release['releaseNotes'] = [{'language': 'en-US', 'text': a.notes}]
call('PUT', f'{edit}/tracks/{a.track}', json={'track': a.track, 'releases': [release]})
call('POST', f'{edit}:validate'); print('Google Play accepts it')
if a.publish:
    call('POST', f'{edit}:commit', timeout=120); print(f'build {code} is released to {a.track}')
else:
    call('DELETE', edit); print('nothing published (add --publish)')
