// Full-rate interleaved f32le stdin -> planar LSB-first DSF. Windows .NET Framework.
using System;
using System.IO;

sealed class DsdEncoder {
    // Error feedback F = B/A - 1. A: fifth order Butterworth high-pass
    // poles (bilinear, tan(wc/2)=0.12). B: zeros at DC and +/-0.024,
    // +/-0.0404 rad/sample at DSD64. Peak NTF gain ~1.47. Independent channel states.
    double s1, s2, s3, s4, s5;
    uint seed;
    readonly double b1, b2;
    DsdEncoder(uint seed, int rate) {
        this.seed = seed;
        // B=(1-z^-1) times two conjugate zero pairs. Halve the angles
        // at 2x rate to keep both notches near 10.78 and 18.15 kHz.
        // Leave the poles unchanged for the same normalized loop bandwidth.
        b1 = rate == 5644800 ? 4.999447975602523 : 4.997792089630914;
        b2 = rate == 5644800 ? 9.998343985562625 : 9.99337720884392;
    }

    int Bit(float sample) {
        seed = unchecked(seed * 1664525u + 1013904223u);
        double v = sample * 0.5 + s1;
        int bit = v + (seed / 4294967296.0 - 0.5) * 0.0001 >= 0 ? 1 : 0;
        double e = (bit * 2 - 1) - v;
        if (!(Math.Abs(e) < 2)) throw new InvalidDataException("DSD modulator overload or invalid PCM");
        double y = e + s1;
        s1 = s2 - b1 * e + 4.227566628059965 * y;
        s2 = s3 + b2 * e - 7.20024343436696 * y;
        s3 = s4 - b2 * e + 6.170282068191358 * y;
        s4 = s5 + b1 * e - 2.6587378753042366 * y;
        s5 = -e + 0.4605922144592792 * y;
        return bit;
    }

    static int Main(string[] args) {
        try { Encode(args); return 0; }
        catch (Exception ex) { Console.Error.WriteLine(ex.Message); return 1; }
    }

    static void Encode(string[] args) {
        int rate = int.Parse(args[0]), channels = int.Parse(args[1]);
        if ((rate != 2822400 && rate != 5644800) || channels < 1 || channels > 2)
            throw new ArgumentException();
        var enc = new DsdEncoder[] { new DsdEncoder(17, rate), new DsdEncoder(12345, rate) };
        byte[] raw = new byte[32768 * channels * 4], block = new byte[4096 * channels];
        float[] pcm = new float[32768 * channels];
        long samples = 0;
        using (var input = Console.OpenStandardInput())
        using (var w = new BinaryWriter(File.Open(args[2], FileMode.Truncate, FileAccess.Write))) {
            w.Write(new byte[92]);
            while (true) {
                int n = 0, m;
                while (n < raw.Length && (m = input.Read(raw, n, raw.Length - n)) > 0) n += m;
                if (n == 0) break;
                if (n % (channels * 4) != 0) throw new InvalidDataException();
                Buffer.BlockCopy(raw, 0, pcm, 0, n);
                Array.Clear(block, 0, block.Length);
                int frames = n / (channels * 4);
                // A final block shorter than a byte is unreadable by byte-based
                // DSF demuxers. Complete only that byte with modulated silence.
                if (frames < 8) {
                    Array.Clear(pcm, frames * channels, (8 - frames) * channels);
                    frames = 8;
                }
                for (int c = 0; c < channels; c++) {
                    var mod = enc[c];
                    for (int i = 0; i < frames; i++)
                        block[c * 4096 + (i >> 3)] |= (byte)(mod.Bit(pcm[i * channels + c]) << (i & 7));
                }
                samples += frames;
                w.Write(block);
            }
            if (samples == 0) throw new InvalidDataException("Empty PCM");
            long size = w.BaseStream.Position;
            w.BaseStream.Position = 0;
            w.Write(0x20445344); w.Write(28L); w.Write(size); w.Write(0L);
            w.Write(0x20746d66); w.Write(52L); w.Write(1); w.Write(0);
            w.Write(channels); w.Write(channels); w.Write(rate); w.Write(1);
            w.Write(samples); w.Write(4096); w.Write(0);
            w.Write(0x61746164); w.Write(size - 80);
        }
    }
}
