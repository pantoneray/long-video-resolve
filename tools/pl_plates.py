"""Polish 1080p corner based on the supplied three-line reference."""
from PIL import Image,ImageFilter
from template_schema import require

def polish_plate(d,work,render):
    scale=4
    require(len(d['badge'])==3,'波兰语角标须为三行')
    rows=[dict(r,px=r['px']*scale,spacing=r['spacing']*scale,ink_weight=w*scale)
          for r,w in zip(d['badge'],(.39,.22,.22))]
    speaker,*lines=render(dict(d,badge=rows),work)
    width=max(im.width for im in lines)
    height=sum(im.height for im in lines)+(2*d['gap']+5)*scale
    require(width<=312*scale and height<=147*scale,'波兰语角标超限')
    mask=Image.new('L',(width,height))
    y=0
    for i,im in enumerate(lines):
        mask.paste(im.getchannel('A'),(0,y))
        y+=im.height+scale*(d['gap']+(5 if i==0 else 0))
    w,h=round(width/scale),round(height/scale)
    ink=mask.resize((w,h),Image.Resampling.LANCZOS)
    x,y=1904-w,1066-h
    plate=Image.new('RGBA',(1920,1080))
    shadow=Image.new('L',(w+16,h+16))
    shadow.paste(ink,(8,8))
    shadow=shadow.filter(ImageFilter.GaussianBlur(1.38)).point(lambda v:round(.79*v))
    plate.paste((5,5,5,255),(x-7,y-6,x+w+9,y+h+10),shadow)
    white=Image.new('RGBA',ink.size,'white')
    white.putalpha(ink)
    plate.alpha_composite(white,(x,y))
    return speaker,plate
