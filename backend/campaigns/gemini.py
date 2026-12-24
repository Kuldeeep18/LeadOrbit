"""Request-local Gemini transport; never mutate SDK global credentials."""
from urllib.parse import quote

import requests


def generate_text(api_key, model, prompt, *, json_response=False):
    """Return candidate text with bounded connect/read timeouts."""
    name = model.removeprefix('models/')
    url = ('https://generativelanguage.googleapis.com/v1beta/models/'
           + quote(name, safe='') + ':generateContent')
    payload = {'contents': [{'parts': [{'text': prompt}]}]}
    if json_response:
        payload['generationConfig'] = {'responseMimeType': 'application/json'}
    try:
        response = requests.post(
            url, headers={'x-goog-api-key': api_key}, json=payload,
            timeout=(5, 60), allow_redirects=False,
        )
        if response.status_code != 200:
            raise ValueError('Unexpected provider status')
        parts = response.json()['candidates'][0]['content']['parts']
        return ''.join(part.get('text', '') for part in parts
                       if not part.get('thought'))
    except Exception:
        # Never propagate provider bodies, request objects or credentials.
        raise RuntimeError('Gemini request failed.') from None
