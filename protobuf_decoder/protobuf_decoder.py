import blackboxprotobuf

class Parser:
    def __init__(self, data=None):
        self.data = data

    def decode(self, data=None):
        raw = data if data else self.data
        if isinstance(raw, str):
            raw = bytes.fromhex(raw)
        result, _ = blackboxprotobuf.decode_message(raw)
        return result
