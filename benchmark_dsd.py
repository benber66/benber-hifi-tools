"""Compare DSF mono bitstreams directly, without the player low-pass filter."""
from pathlib import Path
import subprocess as sp
import tempfile
import numpy as np

def measure(path, rate, f):
    from mutagen.dsf import DSF
    a = DSF(path)
    assert a.info.channels == 1 and a.info.sample_rate == rate and a.info.length >= 1
    bits = np.unpackbits(np.fromfile(path, dtype='u1', offset=92, count=rate//8), bitorder='little')
    x = bits[rate//4:3*rate//4].astype(float)*2-1
    # Periodic Hann and coherent 2 Hz bins. Energy relative to 0.5 peak reference.
    n = len(x)
    power = abs(np.fft.rfft(x*np.hanning(n+1)[:-1]))**2 / (n*n*.375*.25/4)
    if f:
        assert power[f//2] > 1e-12, 'Missing test signal'
        power[f//2-1:f//2+2] = 0
    return [round(float(10*np.log10(max(power[a//2:b//2].sum(),1e-30))),2)
            for a,b in [(20,20002),(20002,50000),(50000,100000)]]

def compare(ff, old, new):
    t = np.arange(96000)/96000
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)/'mono.dsf'
        p.touch()
        for m in (64,128):
            rate = m*44100
            for f,db in [(1000,-1),(10000,-1),(18000,-1),(1000,-60),(1000,-100),(1000,0),(0,0)]:
                x = (10**(db/20)*np.sin(2*np.pi*f*t)).astype('<f4')
                raw = sp.check_output([ff,'-v','error','-f','f32le','-ar','96000','-ac','1','-i','-',
                    '-af',f'aresample={rate}:resampler=soxr:precision=33:osf=dbl:tsf=dblp:dither_method=0','-f','f32le','-'],input=x.tobytes())
                results = []
                for exe in (old,new):
                    sp.run([exe,str(rate),'1',str(p)],input=raw,check=True)
                    results.append(measure(p,rate,f))
                    if exe==old:
                        original=p.read_bytes()
                    elif m==64:
                        assert original==p.read_bytes()
                print(m,f,db,*results,flush=True)

if __name__=='__main__':
    import sys
    compare(*sys.argv[1:])
