"""AES-128-CBC in pure Python for the gateway bodies (VIDEO §5.8): the key comes from the device secret, so it
must stay in this process and never reach a command line (audit H2). Bodies are capped at 8 KB, so speed does
not matter. Checked against the FIPS-197 vector and against openssl in tests/test_gateway.py.
"""


def _xtime(a):
    return ((a << 1) ^ 0x11B) if a & 0x80 else a << 1


def _tables():
    exp, log, x = [0] * 255, [0] * 256, 1
    for i in range(255):  # powers of the generator 3
        exp[i], log[x] = x, i
        x ^= _xtime(x)
    sbox = [0] * 256
    for a in range(256):
        b = exp[(255 - log[a]) % 255] if a else 0  # multiplicative inverse
        s = b
        for _ in range(4):
            b = ((b << 1) | (b >> 7)) & 0xFF
            s ^= b
        sbox[a] = s ^ 0x63
    inv = [0] * 256
    for a, s in enumerate(sbox):
        inv[s] = a

    def mul(a, k):
        return 0 if a == 0 else exp[(log[a] + log[k]) % 255]
    return sbox, inv, {k: [mul(a, k) for a in range(256)] for k in (2, 3, 9, 11, 13, 14)}


SBOX, INV_SBOX, MUL = _tables()


def _round_keys(key):
    assert len(key) == 16
    w, rcon = list(key), 1
    for i in range(4, 44):
        t = w[4 * i - 4:4 * i]
        if i % 4 == 0:
            t = [SBOX[t[1]] ^ rcon, SBOX[t[2]], SBOX[t[3]], SBOX[t[0]]]
            rcon = _xtime(rcon) & 0xFF
        w += [w[4 * i - 16 + j] ^ t[j] for j in range(4)]
    return [w[16 * r:16 * r + 16] for r in range(11)]


def _mix(s, a, b, c, d):
    """MixColumns with the circulant row (a, b, c, d): (2, 3, 1, 1) forward, (14, 11, 13, 9) inverse."""
    out = []
    for col in range(4):
        x = s[4 * col:4 * col + 4]
        for r in range(4):
            v = 0
            for i in range(4):
                k = (a, b, c, d)[(i - r) % 4]
                v ^= x[i] if k == 1 else MUL[k][x[i]]
            out.append(v)
    return out


def encrypt_block(rk, block):
    s = [b ^ k for b, k in zip(block, rk[0])]
    for rnd in range(1, 11):
        s = [SBOX[b] for b in s]
        s = [s[r + 4 * ((c + r) % 4)] for c in range(4) for r in range(4)]
        if rnd < 10:
            s = _mix(s, 2, 3, 1, 1)
        s = [b ^ k for b, k in zip(s, rk[rnd])]
    return bytes(s)


def decrypt_block(rk, block):
    s = [b ^ k for b, k in zip(block, rk[10])]
    for rnd in range(9, -1, -1):
        s = [s[r + 4 * ((c - r) % 4)] for c in range(4) for r in range(4)]
        s = [INV_SBOX[b] for b in s]
        s = [b ^ k for b, k in zip(s, rk[rnd])]
        if rnd > 0:
            s = _mix(s, 14, 11, 13, 9)
    return bytes(s)


def cbc(data, key, iv, decrypt=False):
    """AES-128-CBC without padding: len(data) must be a multiple of 16 (ValueError otherwise)."""
    if len(data) % 16 or len(iv) != 16:
        raise ValueError("AES-CBC needs whole 16-byte blocks")
    rk, prev, out = _round_keys(key), iv, bytearray()
    for i in range(0, len(data), 16):
        block = data[i:i + 16]
        if decrypt:
            out += bytes(a ^ b for a, b in zip(decrypt_block(rk, block), prev))
            prev = block
        else:
            prev = encrypt_block(rk, bytes(a ^ b for a, b in zip(block, prev)))
            out += prev
    return bytes(out)
