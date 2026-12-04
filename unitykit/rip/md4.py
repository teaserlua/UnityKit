import struct
def md4(msg):
    def F(x,y,z): return (x & y) | (~x & z)
    def G(x,y,z): return (x & y) | (x & z) | (y & z)
    def H(x,y,z): return x ^ y ^ z
    def rol(v,s): v &= 0xffffffff; return ((v << s) | (v >> (32-s))) & 0xffffffff
    ml = len(msg)*8; msg += b'\x80'; msg += b'\x00'*((56-len(msg)%64)%64); msg += struct.pack('<Q', ml)
    a,b,c,d = 0x67452301,0xefcdab89,0x98badcfe,0x10325476
    for i in range(0,len(msg),64):
        X = struct.unpack('<16I', msg[i:i+64]); aa,bb,cc,dd = a,b,c,d
        for k,s in zip([0,1,2,3]*4,[3,7,11,19]*4):
            pass
        r1=[(0,3),(1,7),(2,11),(3,19),(4,3),(5,7),(6,11),(7,19),(8,3),(9,7),(10,11),(11,19),(12,3),(13,7),(14,11),(15,19)]
        for j,(k,s) in enumerate(r1):
            if j%4==0: a=rol(a+F(b,c,d)+X[k],s)
            elif j%4==1: d=rol(d+F(a,b,c)+X[k],s)
            elif j%4==2: c=rol(c+F(d,a,b)+X[k],s)
            else: b=rol(b+F(c,d,a)+X[k],s)
        r2=[0,4,8,12,1,5,9,13,2,6,10,14,3,7,11,15]; s2=[3,5,9,13]
        for j,k in enumerate(r2):
            s=s2[j%4]
            if j%4==0: a=rol(a+G(b,c,d)+X[k]+0x5a827999,s)
            elif j%4==1: d=rol(d+G(a,b,c)+X[k]+0x5a827999,s)
            elif j%4==2: c=rol(c+G(d,a,b)+X[k]+0x5a827999,s)
            else: b=rol(b+G(c,d,a)+X[k]+0x5a827999,s)
        r3=[0,8,4,12,2,10,6,14,1,9,5,13,3,11,7,15]; s3=[3,9,11,15]
        for j,k in enumerate(r3):
            s=s3[j%4]
            if j%4==0: a=rol(a+H(b,c,d)+X[k]+0x6ed9eba1,s)
            elif j%4==1: d=rol(d+H(a,b,c)+X[k]+0x6ed9eba1,s)
            elif j%4==2: c=rol(c+H(d,a,b)+X[k]+0x6ed9eba1,s)
            else: b=rol(b+H(c,d,a)+X[k]+0x6ed9eba1,s)
        a=(a+aa)&0xffffffff; b=(b+bb)&0xffffffff; c=(c+cc)&0xffffffff; d=(d+dd)&0xffffffff
    return struct.pack('<4I',a,b,c,d)
def unity_file_id(ns, name):
    return struct.unpack('<i', md4(b's\0\0\0' + (ns + name).encode('utf-8'))[:4])[0]
if __name__ == '__main__':
    # RFC 1320 test vectors
    assert md4(b'').hex() == '31d6cfe0d16ae931b73c59d7e0c089c0', md4(b'').hex()
    assert md4(b'abc').hex() == 'a448017aaf21d8525fc10ae87aa6729d'
    print('md4 ok', unity_file_id('UnityEngine.UI', 'Image'), unity_file_id('TMPro', 'TextMeshProUGUI'))
