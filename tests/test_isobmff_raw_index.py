# SPDX-License-Identifier: GPL-2.0-or-later
"""Authored ISO BMFF metadata fixtures; no camera files or codec payloads."""
import struct
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from isobmff_raw_index import raw_packets


def box(kind, body, *, extended=False, to_eof=False):
    if extended:
        return struct.pack('>I4sQ', 1, kind, 16 + len(body)) + body
    return struct.pack('>I4s', 0 if to_eof else 8 + len(body), kind) + body


def table(kind, rows, *, width=4):
    code = 'I' if width == 4 else 'Q'
    body = bytes(4) + struct.pack('>I', len(rows))
    body += b''.join(struct.pack('>' + code * len(row), *row) for row in rows)
    return box(kind, body)


def metadata(offsets, lengths, *, co64=False, constant=False, per_chunk=1):
    sizes = bytes(4) + struct.pack('>II', lengths[0] if constant else 0, len(lengths))
    if not constant:
        sizes += struct.pack('>' + 'I' * len(lengths), *lengths)
    stbl = box(b'stsz', sizes)
    stbl += table(b'co64' if co64 else b'stco', [(v,) for v in offsets], width=8 if co64 else 4)
    stbl += table(b'stsc', [(1, per_chunk, 1)])
    stbl += table(b'stts', [(len(lengths), 1001)])
    mdia = box(b'hdlr', bytes(8) + b'vide') + box(b'minf', box(b'stbl', stbl))
    return box(b'moov', box(b'trak', box(b'mdia', mdia)))


class Reader:
    """Sparse synthetic file, so a co64 test needs no multi-gigabyte allocation."""
    def __init__(self, size, regions):
        self.size = size
        self.regions = regions
        self.reads = []

    def read_at(self, offset, size):
        if not 0 <= offset <= offset + size <= self.size or size > 4096:
            raise AssertionError('Unexpected file or payload read')
        self.reads.append((offset, size))
        result = bytearray(size)
        for start, data in self.regions:
            lo, hi = max(offset, start), min(offset + size, start + len(data))
            if lo < hi:
                result[lo - offset:hi - offset] = data[lo - start:hi - start]
        return bytes(result)


def reader(data):
    return Reader(len(data), [(0, data)])


class MediaBoundsTests(unittest.TestCase):
    def test_samples_at_payload_boundaries_preserve_packet_metadata(self):
        for co64 in (False, True):
            for constant in (False, True):
                with self.subTest(co64=co64, constant=constant):
                    data = box(b'mdat', bytes(8))
                    data += metadata([8], [4, 4], co64=co64, constant=constant, per_chunk=2)
                    self.assertEqual(raw_packets(reader(data), stream_index=3), [
                        dict(stream_index=3, pts=0, size='4', pos='8'),
                        dict(stream_index=3, pts=1001, size='4', pos='12'),
                    ])

    def test_rejects_headers_metadata_and_nonmedia_boxes(self):
        prefix = box(b'mdat', bytes(8)) + box(b'free', bytes(8))
        for co64 in (False, True):
            for offset in (0, 4, 7, 16, 24, 32, 40):
                with self.subTest(co64=co64, offset=offset):
                    data = prefix + metadata([offset], [1], co64=co64)
                    with self.assertRaisesRegex(ValueError, 'media payload'):
                        raw_packets(reader(data))

    def test_rejects_sample_crossing_payload_end(self):
        for lengths in ([5], [2, 3]):
            with self.subTest(lengths=lengths):
                data = box(b'mdat', bytes(4)) + metadata([8], lengths, per_chunk=len(lengths))
                with self.assertRaisesRegex(ValueError, 'media payload'):
                    raw_packets(reader(data))

    def test_rejects_sample_spanning_adjacent_media_boxes(self):
        data = box(b'mdat', bytes(4)) + box(b'mdat', bytes(4)) + metadata([8], [16])
        with self.assertRaisesRegex(ValueError, 'media payload'):
            raw_packets(reader(data))

    def test_rejects_missing_or_empty_media_payload(self):
        for prefix in (b'', box(b'mdat', b'')):
            with self.subTest(prefix=prefix):
                with self.assertRaisesRegex(ValueError, 'media payload'):
                    raw_packets(reader(prefix + metadata([8], [4])))

    def test_multiple_media_boxes_and_nonmonotonic_chunk_offsets(self):
        prefix = box(b'mdat', bytes(4)) + box(b'free', bytes(4)) + box(b'mdat', bytes(4))
        packets = raw_packets(reader(prefix + metadata([32, 8], [4, 4])))
        self.assertEqual([p['pos'] for p in packets], ['32', '8'])
        self.assertEqual([p['pts'] for p in packets], [0, 1001])

    def test_extended_media_header_is_excluded(self):
        for offset in (8, 15, 16):
            with self.subTest(offset=offset):
                data = box(b'mdat', bytes(4), extended=True) + metadata([offset], [4])
                if offset == 16:
                    self.assertEqual(raw_packets(reader(data))[0]['pos'], '16')
                else:
                    with self.assertRaisesRegex(ValueError, 'media payload'):
                        raw_packets(reader(data))

    def test_media_after_metadata_can_extend_to_eof(self):
        start = len(metadata([0], [4])) + 8
        for to_eof in (False, True):
            with self.subTest(to_eof=to_eof):
                data = metadata([start], [4]) + box(b'mdat', bytes(4), to_eof=to_eof)
                self.assertEqual(raw_packets(reader(data))[0]['pos'], str(start))

    def test_sample_past_eof_is_rejected(self):
        start = len(metadata([0], [5])) + 8
        data = metadata([start], [5]) + box(b'mdat', bytes(4), to_eof=True)
        with self.assertRaises(ValueError):
            raw_packets(reader(data))

    def test_large_co64_offset_does_not_read_frame_payload(self):
        media_end = (1 << 32) + 64
        moov = metadata([media_end - 4], [4], co64=True)
        source = Reader(media_end + len(moov), [
            (0, struct.pack('>I4sQ', 1, b'mdat', media_end)),
            (media_end, moov),
        ])
        self.assertEqual(raw_packets(source)[0]['pos'], str(media_end - 4))
        self.assertLess(sum(size for _, size in source.reads), 1024)
        self.assertTrue(all(offset < 16 or offset >= media_end for offset, _ in source.reads))


if __name__ == '__main__':
    unittest.main()
