"""Regression tests for high_level translation pipeline behaviour."""

import unittest
from unittest.mock import Mock, patch

import numpy as np
import pymupdf

import pdf2zh.high_level as high_level
from pdf2zh.doclayout import YoloResult


def _source_pdf():
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=100)
        page.insert_text((12, 40), "Hello world", fontname="helv", fontsize=12)
        return doc.tobytes()


class TestSubsetFontsOrder(unittest.TestCase):
    def test_each_doc_serialized_right_after_its_own_subset(self):
        """Subsetting both docs before writing either crashed MuPDF on some
        PDFs (heap corruption inside pdf_write_document).  Each doc must be
        written right after its own subset_fonts call."""
        events = []
        orig_subset = pymupdf.Document.subset_fonts
        orig_write = pymupdf.Document.write

        def record_subset(doc, *args, **kwargs):
            events.append(("subset", doc.page_count))
            return orig_subset(doc, *args, **kwargs)

        def record_write(doc, *args, **kwargs):
            events.append(("write", doc.page_count))
            return orig_write(doc, *args, **kwargs)

        model = Mock()
        model.predict.side_effect = lambda image, imgsz=0, conf=0.0: [
            YoloResult(
                [
                    np.array(
                        [0, 0, image.shape[1], image.shape[0], 0.95, 0]
                    )
                ],
                ["text"],
            )
        ]

        source = _source_pdf()
        with (
            patch.object(high_level, "download_remote_fonts", return_value=None),
            patch.object(high_level, "NOTO_NAME", "helv"),
            patch(
                "pdf2zh.translator.GoogleTranslator.translate",
                side_effect=lambda text: "X",
            ),
            patch.object(
                pymupdf.Document, "subset_fonts", new=record_subset
            ),
            patch.object(pymupdf.Document, "write", new=record_write),
        ):
            mono, dual = high_level.translate_stream(
                source,
                lang_in="en",
                lang_out="en",
                service="google",
                thread=1,
                model=model,
                skip_subset_fonts=False,
            )

        self.assertEqual(
            events,
            [("subset", 1), ("write", 1), ("subset", 2), ("write", 2)],
        )
        with pymupdf.open(stream=mono) as doc:
            self.assertEqual(doc.page_count, 1)
        with pymupdf.open(stream=dual) as doc:
            self.assertEqual(doc.page_count, 2)


if __name__ == "__main__":
    unittest.main()
