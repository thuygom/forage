"""Private TOON cache encoding; cache consumers always receive JSON values."""
import toon_format
import json


def dump_value(value):
    return toon_format.dumps(value)


def _reject_json_constant(value):
    raise json.JSONDecodeError('Non-JSON constant',value,0)


def load_value(stored):
    if not isinstance(stored,str):
        return stored
    try:
        return json.loads(stored,parse_constant=_reject_json_constant)
    except json.JSONDecodeError:
        try:
            return toon_format.loads(stored,strict=True)
        except (ValueError,TypeError):
            raise ValueError('Stored value could not be decoded') from None


def dump_document(value):
    if not isinstance(value, (dict, list)):
        raise ValueError('Stored document must be a JSON object or array')
    return toon_format.dumps(value)


def load_document(stored, legacy=None):
    try:
        value = toon_format.loads(stored, strict=True) if stored is not None else legacy
    except (ValueError, TypeError):
        raise ValueError('Stored document could not be decoded') from None
    if not isinstance(value, (dict, list)):
        raise ValueError('Stored document did not decode to a JSON object or array')
    return value


def json_response_body(value):
    def check(item):
        if isinstance(item,dict):
            if any(str(key).endswith('_toon') for key in item):
                raise ValueError('Private storage fields cannot be returned by the API')
            for child in item.values():
                check(child)
        elif isinstance(item,list):
            for child in item:
                check(child)
    if not isinstance(value,(dict,list)):
        raise ValueError('API response must be a JSON object or array')
    if isinstance(value,dict):
        if 'items' in value and not isinstance(value['items'],list):
            raise ValueError('API items must be a JSON array')
        if value.get('profile') is not None and not isinstance(value['profile'],dict):
            raise ValueError('API profile must be a JSON object')
    check(value)
    return json.dumps(value,ensure_ascii=False,allow_nan=False).encode('utf-8')
