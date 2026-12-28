"""Deterministic public views of the finite grid and the orthographic depth probe."""
from base64 import b64encode
from io import BytesIO

from PIL import Image, ImageDraw


def landmark(cell):
    """Every cell has a unique combination of wall tone and post location."""
    row, column = cell
    image = Image.new('RGB', (180, 120), (80 + 36 * row, 130, 170))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 90, 179, 119), fill='#707070')
    x = 18 + 24 * column
    draw.rectangle((x - 7, 20 + row * 10, x + 7, 95), fill='#f1d289')
    return image


def projection(near, side=False):
    """+Y points away from the front camera and rightward in the side camera."""
    image = Image.new('RGB', (180, 120), 'white')
    draw = ImageDraw.Draw(image)
    for x, y, color in [(-1, -1 if near else 1, '#ef8032'), (1, 0, '#307cc4')]:
        u = 90 + 50 * (y if side else x)
        draw.rectangle((u - 16, 44, u + 16, 76), fill=color)
    return image


def encoded(image):
    stream = BytesIO()
    image.save(stream, format='PNG')
    return b64encode(stream.getvalue()).decode('ascii')
