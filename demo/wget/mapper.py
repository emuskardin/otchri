def abstract(raw):
    if raw['exit'] is None:
        return 'fixture action'

    requests = '+'.join(f"{req['method']} {req['status']}" for req in raw['requests']) or 'no request'
    local = raw['after'].get('document.txt')
    if local is None:
        state = 'missing'
    elif local['body'] == raw['remote_body']:
        state = 'current'
    elif local['body'] == '':
        state = 'empty'
    else:
        state = 'older'
    change = 'changed' if raw['before'] != raw['after'] else 'unchanged'
    extras = ' | extra files' if set(raw['after']) - {'document.txt'} else ''
    return f"exit {raw['exit']} | {requests} | {state} | {change}{extras}"
