"""Build the upstream ImageMath integer fix on the pinned Pillow 13.0.0 ABI.

Upstream f1d7ae17507a9131ee5f7599dd045a6ef4d40e08. Rebuild only the
affected extension so that codecs, layout, modes and other math stay unchanged.
"""
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import urllib.request

ARCHIVE = 'https://files.pythonhosted.org/packages/ce/a4/9cc30690a394a8305e8be4c9036aa16d0dfddadd09079860b582f562496d/pillow-13.0.0.tar.gz'
ORIGINAL = 'cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510'
PATCHED = 'b9f69a579e09b5be65c6600de5e09f6b9a9d1659d2ecfced05daae0d23be11b2'


def build(output):
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp)/'pillow.tar.gz'
        urllib.request.urlretrieve(ARCHIVE, archive)
        if sha256(archive.read_bytes()).hexdigest() != ORIGINAL:
            raise ValueError('unexpected Pillow source')
        with tarfile.open(archive) as src:
            for member in src:
                if member.isfile() and member.name.startswith('pillow-13.0.0/src/') and (
                        member.name.endswith('.h') or member.name.endswith('/_imagingmath.c')):
                    src.extract(member, tmp, filter='data')
        source = Path(tmp)/'pillow-13.0.0/src/_imagingmath.c'
        text = source.read_text().replace(
            '#define DIV_I(type, v1, v2) ((v2) != 0) ? (v1) / (v2) : 0',
            '#define DIV_I(type, v1, v2) ((v2) == 0) ? 0 : ((v2) == -1 && (v1) == INT32_MIN) ? INT32_MIN : (v1) / (v2)'
        ).replace('#define MOD_I(type, v1, v2) ((v2) != 0) ? (v1) % (v2) : 0',
                  '#define MOD_I(type, v1, v2) ((v2) == 0 || (v2) == -1) ? 0 : (v1) % (v2)')
        if sha256(text.encode()).hexdigest() != PATCHED:
            raise ValueError('unexpected backport')
        source.write_text(text)
        link = ['-bundle','-undefined','dynamic_lookup'] if sys.platform=='darwin' else ['-shared']
        subprocess.run(['cc',*link,'-O2','-fPIC','-I'+sysconfig.get_path('include'),source,'-o',output,'-lm'],check=True)


def install(binary):
    import PIL
    if PIL.__version__ != '13.0.0' or sys.version_info[:2] != (3,11):
        raise ValueError('unreviewed Pillow ABI')
    target = Path(PIL.__file__).parent/('_imagingmath'+sysconfig.get_config_var('EXT_SUFFIX'))
    if not target.is_file():
        raise ValueError('missing Pillow extension')
    temp = target.with_suffix('.new')
    shutil.copyfile(binary, temp)
    temp.replace(target)
    target.with_suffix('.backport').write_text(PATCHED+' '+sha256(target.read_bytes()).hexdigest())
    subprocess.run([sys.executable,'-I',__file__,'verify'],check=True)


def verify():
    from PIL import Image, ImageMath, _imagingmath, __version__
    target = Path(_imagingmath.__file__)
    if __version__!='13.0.0' or target.with_suffix('.backport').read_text()!=PATCHED+' '+sha256(target.read_bytes()).hexdigest():
        raise ValueError('unverified ImageMath extension')
    for x,y,quotient,remainder in [(-2147483648,-1,-2147483648,0),(7,3,2,1),(-7,3,-2,-1),(7,0,0,0)]:
        a,b = Image.new('I',(1,1),x),Image.new('I',(1,1),y)
        for op,expected in [(lambda v:v['a']/v['b'],quotient),(lambda v:v['a']%v['b'],remainder)]:
            if ImageMath.lambda_eval(op,a=a,b=b).getpixel((0,0))!=expected:
                raise ValueError('ImageMath result mismatch')
    print('CVE-2026-137940 backport verified',sha256(target.read_bytes()).hexdigest())


if __name__=='__main__':
    {'build':build,'install':install,'verify':verify}[sys.argv[1]](*sys.argv[2:])
