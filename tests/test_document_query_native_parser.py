import asyncio
import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from plugins._document_query.helpers.native_linux_parser import (
    MAX_INPUT_BYTES, NativeParserUnavailable, parse_native_document, probe_native_parser,
)


def test_native_parser_reads_text_and_pdf():
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({
        NameObject('/F1'): DictionaryObject({NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})})})
    stream = DecodedStreamObject()
    stream.set_data(b'BT /F1 12 Tf 10 100 Td (PDF-ISOLATED-OK) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(stream)
    pdf = io.BytesIO()
    writer.write(pdf)

    async def run():
        await probe_native_parser()
        assert await parse_native_document(b'TEXT-ISOLATED-OK', 'text/plain', 15) == 'TEXT-ISOLATED-OK'
        assert 'PDF-ISOLATED-OK' in await parse_native_document(pdf.getvalue(), 'application/pdf', 15)
        with pytest.raises(ValueError):
            await parse_native_document(b'x' * (MAX_INPUT_BYTES + 1), 'text/plain', 15)
        with pytest.raises(ValueError):
            await parse_native_document(b'x', 'image/png', 15)
        with pytest.raises(ValueError):
            await parse_native_document(b'not pdf', 'application/pdf', 15)
        with pytest.raises(ValueError):
            await parse_native_document(b'\xff', 'text/plain', 15)
        with pytest.raises(NativeParserUnavailable):
            await parse_native_document(b'text', 'text/plain', 0.000001)
        task = asyncio.create_task(parse_native_document(b'text', 'text/plain', 15))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await parse_native_document(b'after cancellation', 'text/plain', 15) == 'after cancellation'
    asyncio.run(run())
