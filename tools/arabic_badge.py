"""Justify the three approved Cairo rows without touching joined Arabic glyphs."""
from PIL import Image


def justified(badge, rows):
    # Cuts are transparent columns in the pinned 1080p Cairo render.
    # Keep the shadow and the diacritics attached to each word.
    original = badge.crop((1500, 900, 1920, 1080))
    output = Image.new('RGBA', original.size)
    cuts = [(96,118,328,372), (126,142,316,366), (150,167,303,359)]
    for i, (spec, (y, bottom, a, b)) in enumerate(zip(rows, cuts, strict=True)):
        row = original.crop((0, y, 420, bottom))
        if len(spec['text'].split()) != 3 or any(row.crop((x,0,x+1,row.height)).getbbox() for x in (a,b)):
            raise ValueError('阿语角标词界变化，请复核 Cairo 字形')
        left, _, right, _ = row.getchannel('A').point(lambda v: 255 if v>120 else 0).getbbox()
        # Last word has an extra anti-aliased column in the composited frame.
        shifts = (258-left-int(i==2), round((258-left+403-right)/2), 403-right)
        for x, end, shift in zip((0,a,b), (a,b,420), shifts):
            output.alpha_composite(row.crop((x,0,end,row.height)), (x+shift,y))
    if original.getchannel('A').histogram() != output.getchannel('A').histogram():
        raise ValueError('阿语角标出现裁切或重叠')
    final = badge.copy()
    final.paste(output, (1500,900))
    return final
