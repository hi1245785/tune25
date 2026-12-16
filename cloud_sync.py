"""Optional tune25 Supabase client for the desktop player.
Uses the same Supabase Auth users and database as the community website.
Never embed a Supabase service-role key in a desktop client.
"""
import json
import urllib.error
import urllib.parse
import urllib.request

class Tune25Cloud:
    def __init__(self, project_url, anon_key):
        self.base = project_url.rstrip('/')
        self.key = anon_key
        self.access_token = None
        self.user = None

    def _request(self, method, path, payload=None, authenticated=True, prefer=None):
        body = None if payload is None else json.dumps(payload).encode('utf-8')
        headers = {'apikey': self.key, 'Content-Type': 'application/json'}
        headers['Authorization'] = 'Bearer ' + (self.access_token if authenticated and self.access_token else self.key)
        if prefer: headers['Prefer'] = prefer
        req = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=18) as response:
                raw = response.read().decode('utf-8', errors='replace')
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', errors='replace')
            raise RuntimeError('tune25 cloud error %s: %s' % (exc.code, detail[:500]))

    def sign_in(self, email, password):
        result = self._request('POST', '/auth/v1/token?grant_type=password',
                               {'email': email, 'password': password}, authenticated=False)
        self.access_token, self.user = result.get('access_token'), result.get('user')
        return self.user

    def sign_out(self):
        if self.access_token:
            try: self._request('POST', '/auth/v1/logout', {})
            finally: self.access_token, self.user = None, None

    def public_catalogue(self, limit=100):
        query = urllib.parse.urlencode({'select':'id,title,artist,album,cover_url,favourite_count,first_favourited_by',
                                        'status':'eq.approved','order':'created_at.desc','limit':str(limit)})
        return self._request('GET', '/rest/v1/songs?' + query)

    def favourite(self, song_id):
        return self._request('POST', '/rest/v1/rpc/toggle_song_favourite', {'p_song_id': song_id})

    def submit_metadata(self, title, artist, album=None):
        if not self.user: raise RuntimeError('Sign in before submitting a song.')
        return self._request('POST', '/rest/v1/songs', {
            'title': title, 'artist': artist, 'album': album,
            'submitted_by': self.user['id'], 'status': 'pending'
        }, prefer='return=representation')
