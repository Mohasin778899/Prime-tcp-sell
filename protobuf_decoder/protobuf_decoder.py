import struct

class Parser:
    def __init__(self, data=None):
        self.data = data

    def decode(self, data=None):
        raw = data if data else self.data
        if isinstance(raw, str):
            raw = bytes.fromhex(raw)
        return self._decode(raw)

    def _decode(self, data):
        result = {}
        pos = 0
        while pos < len(data):
            try:
                tag, pos = self._read_varint(data, pos)
                field = tag >> 3
                wire = tag & 0x7
                if wire == 0:
                    val, pos = self._read_varint(data, pos)
                    result[str(field)] = val
                elif wire == 2:
                    length, pos = self._read_varint(data, pos)
                    val = data[pos:pos+length]
                    pos += length
                    try:
                        result[str(field)] = val.decode('utf-8')
                    except:
                        result[str(field)] = val.hex()
                elif wire == 5:
                    val = struct.unpack('<f', data[pos:pos+4])[0]
                    pos += 4
                    result[str(field)] = val
                elif wire == 1:
                    val = struct.unpack('<d', data[pos:pos+8])[0]
                    pos += 8
                    result[str(field)] = val
                else:
                    break
            except:
                break
        return result

    def _read_varint(self, data, pos):
        result = 0
        shift = 0
        while True:
            b = data[pos]
            pos += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return result, pos
