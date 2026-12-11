"""Espressif BLE provisioning endpoints used by the iPhone setup app."""
import hashlib
import hmac
import json
import secrets
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

VERSION = json.dumps(
    {"prov": {"ver": "v1.1", "sec_ver": 1, "cap": ["wifi_scan"]}},
    separators=(",", ":"),
).encode()


def varint(value):
    value &= (1 << 64) - 1
    data = bytearray()
    while value >= 128:
        data.append((value & 127) | 128)
        value >>= 7
    data.append(value)
    return bytes(data)


def unpack(data):
    def read_int(pos):
        result = 0
        for shift in range(0, 70, 7):
            if pos >= len(data):
                break
            byte = data[pos]
            pos += 1
            result |= (byte & 127) << shift
            if byte < 128:
                return result, pos
        raise ValueError("Malformed protobuf")

    fields = {}
    pos = 0
    while pos < len(data):
        tag, pos = read_int(pos)
        number, wire_type = divmod(tag, 8)
        if not number or wire_type not in (0, 2):
            raise ValueError("Unsupported protobuf field")
        value, pos = read_int(pos)
        if wire_type == 2:
            if value > len(data)-pos:
                raise ValueError("Truncated protobuf field")
            value, pos = data[pos:pos+value], pos+value
        fields[number] = value
    return fields


def number(field, value):
    return varint(field << 3) + varint(value)


def blob(field, data):
    return varint((field << 3) | 2) + varint(len(data)) + data


def envelope(msg, payload, status=None):
    prefix = number(1, msg)
    if status is not None:
        prefix += number(2, status)
    return prefix + blob(10 + msg, payload)


class HandshakeError(ValueError):
    """A secret-free diagnosis of a rejected security message."""


class Session:
    def __init__(self, proof):
        self.proof = proof
        self.stream = None
        self.ready = False
        self.started = time.monotonic()
        self.config = None
        self.response = {}
        self.state = 2
        self.reason = 0
        self.connected = None
        self.scan_ready = False
        self.scan_running = False
        self.aps = []

    def negotiate(self, raw):
        req = unpack(raw)
        if req.get(2) != 1:
            version = req.get(2, 0)
            reported = version if isinstance(version, int) and 0 <= version <= 255 else "malformed"
            raise HandshakeError(f"Unsupported security version {reported}")
        data = unpack(req.get(11,b""))
        msg = data.get(1, 0)
        if msg == 0:
            self.ready = False
            self.config = None
            self.client = unpack(data.get(20, b"")).get(1, b"")
            if not isinstance(self.client, bytes) or len(self.client) != 32:
                raise HandshakeError("Incomplete client public key")
            private = X25519PrivateKey.generate()
            shared = private.exchange(X25519PublicKey.from_public_bytes(self.client))
            self.public = private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            digest = hashlib.sha256(self.proof).digest()
            nonce = secrets.token_bytes(16)
            key = bytes(a ^ b for a,b in zip(shared,digest))
            self.shared, self.nonce = shared, nonce
            self.stream = Cipher(algorithms.AES(key), modes.CTR(nonce)).encryptor()
            payload = blob(2,self.public) + blob(3,nonce)
            return number(2,1) + blob(11,number(1,1) + blob(21,payload))
        if msg == 2 and self.stream is not None and not self.ready:
            test = unpack(data.get(22, b"")).get(2, b"")
            if not isinstance(test, bytes) or len(test)!=32 or not hmac.compare_digest(self.stream.update(test),self.public):
                self.stream = None
                error = self.proof_diagnosis(test)
                del self.shared, self.nonce
                raise HandshakeError(error)
            del self.shared, self.nonce
            self.ready = True
            payload = blob(3,self.stream.update(self.client))
            return number(2,1) + blob(11,number(1,3) + blob(23,payload))
        raise HandshakeError("Unexpected message order in security handshake")

    def proof_diagnosis(self, test):
        if not isinstance(test, bytes) or len(test) != 32:
            return "Client returned an incomplete proof"
        candidates = [
            (b"abcd1234", "iPhone app used its default example code"),
            (b"", "iPhone app did not apply a setup code"),
            (self.proof.upper(), "iPhone app used the code in uppercase"),
            (self.proof + b" ", "iPhone app used a code with a trailing space"),
        ]
        for candidate, description in candidates:
            if candidate == self.proof:
                continue
            key = self.shared
            if candidate:
                digest = hashlib.sha256(candidate).digest()
                key = bytes(a ^ b for a,b in zip(key,digest))
            probe = Cipher(algorithms.AES(key), modes.CTR(self.nonce)).encryptor()
            if hmac.compare_digest(probe.update(test),self.public):
                return description
        return "Proof of possession verification failed after key exchange"

    def transaction(self, endpoint, raw, server):
        self.started = time.monotonic()
        if endpoint == "proto-ver":
            return VERSION
        if endpoint == "prov-session":
            return self.negotiate(raw)
        if not self.ready:
            raise ValueError("Authenticate before Wi-Fi configuration")
        try:
            request = unpack(self.stream.update(raw))
            msg = request.get(1,0)
            body = unpack(request.get(10+msg,b""))
            if endpoint == "prov-scan":
                response = self.scan(msg,body,server)
            else:
                response = self.wifi(msg,body,server)
        except (ValueError, KeyError, TypeError, OverflowError):
            self.ready = False
            self.config = None
            raise
        return self.stream.update(response)

    def scan(self,msg,body,server):
        if msg == 0:
            server.scan(self, bool(body.get(1, 0)))
            return envelope(1,b"",0)
        if msg == 2:
            return envelope(3,number(1,int(self.scan_ready)) + number(2,len(self.aps)),0)
        if msg == 4:
            offset = body.get(1,0)
            count = min(body.get(2,4),7)
            rows = (blob(1,ssid)+number(2,ch)+number(3,rssi)+blob(4,bssid)+number(5,auth)
                    for ssid,ch,rssi,bssid,auth in self.aps[offset:offset+count])
            return envelope(5,b"".join(blob(1,row) for row in rows),0)
        raise ValueError("Unsupported scan command")

    def wifi(self,msg,body,server):
        if msg == 0:
            result = number(2,self.state)
            if self.state == 0 and self.connected:
                ip,ssid,auth,bssid,ch = self.connected
                result += blob(11,blob(1,ip.encode())+number(2,auth)+blob(3,ssid)+
                               blob(4,bssid)+number(5,ch))
            elif self.state == 3:
                result += number(10,self.reason)
            return envelope(1,result)
        if msg == 2:
            ssid,pwd=body.get(1,b""),body.get(2,b"")
            if not isinstance(ssid,bytes) or not 1<=len(ssid)<=32:
                return envelope(3,number(1,4))
            if not isinstance(pwd,bytes) or (pwd and not 8<=len(pwd)<=63) or b"\0" in pwd:
                return envelope(3,number(1,4))
            self.config=(ssid,pwd.decode("utf-8"))
            return envelope(3,b"")
        if msg == 4:
            if self.config is None or not server.connect(self,self.config):
                return envelope(5,number(1,4))
            self.config=None
            self.state=1
            return envelope(5,b"")
        raise ValueError("Unsupported Wi-Fi command")
