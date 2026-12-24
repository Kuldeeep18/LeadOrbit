"""Request-local Gemini transport; never mutate SDK global credentials."""
from time import monotonic, sleep
from urllib.parse import quote

import requests


def generate_text(api_key, model, prompt, *, json_response=False, allow_blank=False):
    """Return candidate text with bounded connect/read timeouts."""
    name = model.removeprefix('models/')
    url = ('https://generativelanguage.googleapis.com/v1beta/models/'
           + quote(name, safe='') + ':generateContent')
    payload = {'contents': [{'parts': [{'text': prompt}]}]}
    if json_response:
        payload['generationConfig'] = {'responseMimeType': 'application/json'}
    try:
        # Retry explicit service-unavailable responses only, matching the old SDK.
        # Three attempts maximum; avoid replaying ambiguous network timeouts.
        deadline = monotonic() + 75
        for attempt in range(3):
            remaining = deadline - monotonic()
            if remaining <= 1:
                raise ValueError('Retry budget exhausted')
            connect = min(5, remaining / 2)
            read = min(60, remaining - connect)
            response = requests.post(
                url, headers={'x-goog-api-key': api_key}, json=payload,
                timeout=(connect, read), allow_redirects=False,
            )
            if response.status_code != 503 or attempt == 2:
                break
            delay = 2 ** attempt
            if deadline - monotonic() <= delay + 1:
                raise ValueError('Retry budget exhausted')
            sleep(delay)
        if response.status_code != 200:
            raise ValueError('Unexpected provider status')
        parts = response.json()['candidates'][0]['content']['parts']
        text = ''.join(part.get('text', '') for part in parts
                       if not part.get('thought'))
        if not text.strip() and not allow_blank:
            raise ValueError('Missing candidate text')
        return text
    except Exception:
        # Never propagate provider bodies, request objects or credentials.
        raise RuntimeError('Gemini request failed.') from None
