from flask import Flask, request, jsonify, send_from_directory, session, redirect, url_for
import os
import re
from urllib.parse import parse_qsl, quote, unquote, urlsplit, urlunsplit
import requests
from flask_session import Session

app = Flask(__name__, static_folder='public', static_url_path='/public')

# Secret key for sessions
app.secret_key = 'paramify_api_browser_sess_key'

# Configure session to store in filesystem
app.config['SESSION_TYPE'] = 'filesystem'
Session(app)

# Path to the 'public' folder where static assets are stored
PUBLIC_FOLDER = 'public'

# The server sends requests (with the user's API token) only to these Paramify hosts, over HTTPS.
# To use another Paramify deployment, list its host(s) in PARAMIFY_EXTRA_HOSTS, comma-separated.
DEFAULT_PARAMIFY_HOSTS = ('app.paramify.com', 'demo.paramify.com', 'stage.paramify.com')
ALLOWED_API_HOSTS = frozenset(
    host.strip().lower()
    for host in (*DEFAULT_PARAMIFY_HOSTS, *os.environ.get('PARAMIFY_EXTRA_HOSTS', '').split(','))
    if host.strip()
)

# One URL path segment: unreserved characters plus percent-escapes (what encodeURIComponent produces).
_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~!*'()%-]+")
# Characters allowed in a query string the UI sends, e.g. "projectId=<uuid>".
_QUERY_RE = re.compile(r"[A-Za-z0-9._~!*'()%=&+-]*")


class UnsafeURLError(ValueError):
    """A URL or endpoint that could send the request somewhere other than the Paramify API."""


def _safe_segment(segment):
    # Reject anything that is (or decodes to) a traversal or a separator.
    if not _SEGMENT_RE.fullmatch(segment):
        raise UnsafeURLError('invalid path segment')
    decoded = unquote(segment)
    if decoded in ('.', '..') or any(c in decoded for c in '/\\?#@') or any(ord(c) < 0x20 for c in decoded):
        raise UnsafeURLError('invalid path segment')
    return segment


def normalize_api_url(raw_url):
    """Return the canonical base API URL (https://<allowed host>/<path>) or raise UnsafeURLError."""
    if not isinstance(raw_url, str):
        raise UnsafeURLError('API URL must be a string')
    parts = urlsplit(raw_url.strip())
    if parts.scheme != 'https':
        raise UnsafeURLError('API URL must use https')
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError('API URL must not contain credentials')
    host = (parts.hostname or '').lower()
    if host not in ALLOWED_API_HOSTS:
        raise UnsafeURLError('host is not an allowed Paramify host (see PARAMIFY_EXTRA_HOSTS)')
    if parts.port not in (None, 443):
        raise UnsafeURLError('API URL must not set a port')
    if parts.query or parts.fragment:
        raise UnsafeURLError('API URL must not have a query or fragment')
    path = parts.path.rstrip('/')
    if path:
        if not path.startswith('/'):
            raise UnsafeURLError('invalid API URL path')
        for segment in path[1:].split('/'):
            _safe_segment(segment)
    # Rebuild from the validated pieces only.
    return urlunsplit(('https', host, path, '', ''))


def build_api_request(api_url, endpoint):
    """Return (url, params) for an endpoint path under api_url, or raise UnsafeURLError.

    The endpoint is a path relative to the API base, e.g. "/projects/<id>" or "/issues?projectId=<id>".
    """
    base = normalize_api_url(api_url)
    if not isinstance(endpoint, str) or not endpoint.startswith('/') or endpoint.startswith('//'):
        raise UnsafeURLError('endpoint must be a path starting with "/"')
    if '#' in endpoint or '\\' in endpoint or any(ord(c) < 0x20 or ord(c) == 0x7f for c in endpoint):
        raise UnsafeURLError('invalid characters in endpoint')
    path, _, query = endpoint.partition('?')
    segments = path[1:].split('/')
    if not all(segments):
        raise UnsafeURLError('endpoint has an empty path segment')
    safe_path = '/'.join(quote(unquote(_safe_segment(s)), safe="-._~!*'()") for s in segments)
    if not _QUERY_RE.fullmatch(query):
        raise UnsafeURLError('invalid characters in endpoint query')
    params = parse_qsl(query, keep_blank_values=True)

    url = f'{base}/{safe_path}'
    # Belt and braces: the final URL must still point at the validated host and base path.
    final, base_parts = urlsplit(url), urlsplit(base)
    if (final.scheme, final.netloc) != (base_parts.scheme, base_parts.netloc) or not final.path.startswith(base_parts.path + '/'):
        raise UnsafeURLError('endpoint escapes the API base URL')
    return url, params

# Root URL to serve the HTML file directly from the public folder
@app.route('/')
def index():
    return send_from_directory(PUBLIC_FOLDER, 'main.html')

# Logout endpoint to destroy the session
@app.route('/logout')
def logout():
    session.clear()  # Clear the session
    return redirect(url_for('index'))

# Login endpoint to validate API URL and token
@app.route('/login', methods=['POST'])
def login():
    # Clear any previous session values
    session['isAuthenticated'] = False
    session['apiURL'] = ""
    session['apiToken'] = ""

    # Get the user supplied inputs
    body = request.get_json(silent=True) or {}
    api_token = body.get('apiToken', '')
    try:
        # Only ever call an allowed Paramify host (blocks SSRF via a user-supplied URL).
        api_url = normalize_api_url(body.get('apiURL', ''))
    except UnsafeURLError as error:
        print(f"Rejected API URL: {error}")
        return jsonify({'error': f'Invalid API URL: {error}'}), 400

    try:
        # Per OpenAPI spec, Paramify supports HTTP bearer auth and a deprecated apiKey scheme
        # that uses a header literally named "Bearer". Some environments/keys may still require it.
        auth_headers = {
            'Authorization': f'Bearer {api_token}',
            'Bearer': api_token,
        }
        # Make a request to the API to validate the URL and token
        # Paramify API uses Bearer token authentication
        response = requests.get(
            f'{api_url}/projects',
            headers=auth_headers
        )

        if response.status_code == 200:
            # If successful, store in session

            session['isAuthenticated'] = True
            session['apiURL'] = api_url
            session['apiToken'] = api_token

            print("Successful Login")
            return redirect(url_for('index'))
        else:
            return jsonify({'error': 'Invalid URL or Token.  Error: ' + str(response.status_code)}), response.status_code

    except requests.RequestException as error:
        print(f"Authentication failed: {error}")
        return jsonify({'error': 'Invalid URL or Token'}), 400

# Execute endpoint for making API calls
@app.route('/execute', methods=['POST'])
def execute():
    # Check if user is authenticated
    if not session.get('isAuthenticated', False):
        return jsonify({'error': 'Not authenticated. Please login first.'}), 401
    
    endpoint = (request.get_json(silent=True) or {}).get('endpoint', '')
    api_url = session.get('apiURL', '')
    api_token = session.get('apiToken', '')

    try:
        # Keep the request on the logged-in Paramify host and API base path (blocks SSRF via the endpoint).
        url, params = build_api_request(api_url, endpoint)
    except UnsafeURLError as error:
        print(f"Rejected endpoint {endpoint!r}: {error}")
        return jsonify({'error': f'Invalid endpoint: {error}'}), 400

    try:
        auth_headers = {
            'Authorization': f'Bearer {api_token}',
            'Bearer': api_token,
        }
        # Make a request to the API endpoint
        # Paramify API uses Bearer token authentication
        response = requests.get(
            url,
            params=params,
            headers=auth_headers
        )
        
        # Return JSON when possible, otherwise wrap raw response in JSON so the UI can render it.
        content_type = response.headers.get('Content-Type', '')
        try:
            data = response.json()
            return jsonify(data), response.status_code
        except ValueError:
            return (
                jsonify(
                    {
                        "nonJsonResponse": True,
                        "status_code": response.status_code,
                        "content_type": content_type,
                        "endpoint": endpoint,
                        "raw": response.text,
                    }
                ),
                response.status_code,
            )

    except requests.RequestException as error:
        print(f"Error executing API call: {error}")
        return jsonify({'error': 'Failed to execute API call'}), 500

# Serve favicon
@app.route('/favicon.ico')
def favicon():
    return send_from_directory(PUBLIC_FOLDER, 'favicon.ico', mimetype='image/vnd.microsoft.icon')

# Serve static files (CSS, JS, images) from the /public folder
@app.route('/<path:filename>')
def serve_public_files(filename):
    return send_from_directory(PUBLIC_FOLDER, filename)

if __name__ == '__main__':
    app.run(port=3000, debug=True)
