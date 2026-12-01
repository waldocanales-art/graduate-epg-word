"""Graduate EPG Word V2: fail-closed unsigned draft renderer."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from lxml import etree as ET
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel, Field, ConfigDict
from io import BytesIO
import base64, hmac, os, re, subprocess, tempfile, shutil, json
from datetime import date

BASE=Path(__file__).resolve().parent
TEMPLATE_DIR=Path(os.environ.get('TEMPLATE_DIR',str(BASE/'templates')))
KEYS=['ACTA_SUSTENTACION','ACTA_ORIGINALIDAD','AUTORIZACION_PUBLICACION','DECLARACION_ORIGINALIDAD','DECLARACION_JURADA','METADATA_1','METADATA_2','METADATA_3']
FILES=['01_Plantilla_Acta_Sustentacion_WORD.docx','02_Plantilla_Acta_Aprobacion_Originalidad_WORD.docx','03_Plantilla_Autorizacion_Publicacion_WORD.docx','04_Plantilla_Declaracion_Originalidad_Autor_WORD.docx','05_Plantilla_Declaracion_Jurada_Autoria_WORD.docx','06_Plantilla_Hoja_Metadatos_1_Autor_WORD.docx','07_Plantilla_Hoja_Metadatos_2_Autores_WORD.docx','08_Plantilla_Hoja_Metadatos_3_Autores_WORD.docx']
TEMPLATES=dict(zip(KEYS,FILES)); W='http://schemas.openxmlformats.org/wordprocessingml/2006/main'; NS={'w':W}; TOKEN=re.compile(r'\{\{([A-Z0-9_]+)\}\}')
CC=['CC0','CC_BY','CC_BY_SA','CC_BY_ND','CC_BY_NC','CC_BY_NC_SA','CC_BY_NC_ND']; ODC=['ODC_BY','ODC_ODBL','ODC_THIRD']
class RenderRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    template_key:str
    group_id:str=Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')
    author_count:int=Field(ge=1,le=3)
    fields:dict[str,str]
    make_pdf:bool=True
    mode:str='draft'
    images:dict=Field(default_factory=dict)

def fail(message):raise HTTPException(422,message)
def paragraphs(root):
    for p in root.xpath('//w:p',namespaces=NS):
        ts=[t for t in p.xpath('.//w:t',namespaces=NS) if next(t.iterancestors('{'+W+'}p'),None) is p]
        if ts:yield ts

def keys_in(path):
    with ZipFile(path) as z:
        return set().union(*(set(TOKEN.findall(''.join(t.text or '' for t in ts))) for n in z.namelist() if n.startswith('word/') and n.endswith('.xml') for ts in paragraphs(ET.fromstring(z.read(n)))))

def prepare(req, required):
    if req.mode!='draft' or req.images:fail('Solo borradores sin firmas ni huellas; la firma se realiza por el titular en un circuito autorizado externo.')
    if req.template_key.startswith('METADATA_') and req.template_key!=f'METADATA_{req.author_count}':fail('Cantidad de autores incompatible con plantilla')
    f=dict(req.fields)
    if any(len(v)>4000 or '{{' in v or '}}' in v or any(ord(c)<32 and c not in '\n\t' for c in v) for v in f.values()):fail('Valor inválido')
    if 'TITLE' in f:f['TITLE_UPPER']=f['TITLE'].upper()
    if 'PROGRAM' in f:f['PROGRAM_UPPER']=f['PROGRAM'].upper();f['PROGRAM_FULL']='Escuela de Posgrado – Maestría en '+f['PROGRAM']
    names=[f.get(f'AUTHOR{i}_NAME','').strip() for i in range(1,req.author_count+1)]
    if all(names):f['AUTHORS_DISPLAY']='; '.join(names);f['AUTHORS_UPPER']=f['AUTHORS_DISPLAY'].upper()
    # Grammar/gender labels remain explicit, not inferred from names.
    if req.template_key=='DECLARACION_JURADA':
        for i in range(req.author_count+1,4):
            for suffix in ('NAME','ID'):f[f'AUTHOR{i}_{suffix}']=''
    if req.template_key=='AUTORIZACION_PUBLICACION':
        access=f.get('ACCESS');cc=f.get('CC_LICENSE');odc=f.get('DATA_LICENSE')
        if access not in ('OPEN','EMBARGO','RESTRICTED'):fail('ACCESS obligatorio y exclusivo')
        if cc not in CC+['NONE']:fail('CC_LICENSE obligatorio; NONE solo por decisión del autor')
        if odc not in ODC+['NOT_APPLICABLE']:fail('DATA_LICENSE obligatorio')
        if odc=='ODC_THIRD':fail('Tercera licencia Open Data ambigua en modelo: requiere validación institucional')
        for x in ('OPEN','EMBARGO','RESTRICTED'):f['ACCESS_'+x+'_MARK']='X' if x==access else ' '
        for x in CC+ODC:f[x+'_MARK']='X' if x in (cc,odc) else ' '
        if access=='EMBARGO':
            if not f.get('EMBARGO_DATE','').strip() or not f.get('ACCESS_JUSTIFICATION','').strip():fail('Embargo requiere fecha y justificación documentada')
            try: date.fromisoformat(f['EMBARGO_DATE'])
            except ValueError:fail('EMBARGO_DATE requiere YYYY-MM-DD')
        else:f['EMBARGO_DATE']='—'
        if access=='RESTRICTED' and not f.get('ACCESS_JUSTIFICATION','').strip():fail('Restricción requiere justificación')
    if 'SIMILARITY' in required:
        try:sim=float(f.get('SIMILARITY',''));assert 0<=sim<=100
        except (ValueError,AssertionError):fail('SIMILARITY debe estar entre 0 y 100 y provenir del reporte')
    if 'SCORE' in required:
        try:score=float(f.get('SCORE',''));assert 0<=score<=20
        except (ValueError,AssertionError):fail('SCORE debe estar entre 0 y 20')
        if f.get('VERDICT') not in ('APROBADO','DESAPROBADO'):fail('VERDICT inválido')
    if 'OCDE_DISCIPLINES' in required:
        uris=set(re.findall(r'https://purl\.org/pe-repo/ocde/ford#[0-9.]+',f.get('OCDE_DISCIPLINES','')))
        if len(uris)<2:fail('Se requieren dos URI OCDE distintas')
    optional={f'AUTHOR{i}_{s}' for i in range(req.author_count+1,4) for s in ('NAME','ID')} if req.template_key=='DECLARACION_JURADA' else set()
    missing=sorted(k for k in required-optional if k not in f or (not f[k].strip() and not k.endswith('_MARK')))
    if missing:fail({'missing_fields':missing})
    return f

def substitute(path,values,out):
    with ZipFile(path) as z, ZipFile(out,'w',ZIP_DEFLATED) as dst:
        for n in z.namelist():
            data=z.read(n)
            if n.startswith('word/') and n.endswith('.xml'):
                root=ET.fromstring(data)
                for ts in paragraphs(root):
                    old=''.join(t.text or '' for t in ts)
                    # Replace each token across runs, preserving all unrelated characters and styles.
                    for match in reversed(list(TOKEN.finditer(old))):
                        start,end=match.span(); offset=0; first=True
                        for t in ts:
                            s=t.text or ''; nxt=offset+len(s)
                            if offset<end and nxt>start:
                                a=max(0,start-offset);b=min(len(s),end-offset)
                                t.text=s[:a]+(values[match.group(1)] if first else '')+s[b:]; first=False
                                t.set('{http://www.w3.org/XML/1998/namespace}space','preserve')
                            offset=nxt
                    # Explicit newlines for metadata, preserving the Word run.
                    for t in ts:
                        if '\n' in (t.text or ''):
                            lines=t.text.split('\n');t.text=lines[0];parent=t.getparent();pos=parent.index(t)+1
                            for line in lines[1:]:
                                parent.insert(pos,ET.Element('{'+W+'}br'));pos+=1
                                e=ET.Element('{'+W+'}t');e.text=line;parent.insert(pos,e);pos+=1
                data=ET.tostring(root,encoding='UTF-8',xml_declaration=True,standalone=True)
            dst.writestr(n,data)
    if keys_in(out):raise HTTPException(500,'Variables sin resolver')

def render(req):
    path=TEMPLATE_DIR/TEMPLATES.get(req.template_key,'__missing__')
    if req.template_key not in TEMPLATES:fail('Plantilla desconocida')
    if not path.is_file():raise HTTPException(503,'Plantilla no instalada')
    values=prepare(req,keys_in(path))
    with tempfile.TemporaryDirectory() as d:
        d=Path(d);out=d/f'{req.template_key}_{req.group_id}_BORRADOR.docx'
        substitute(path,values,out)
        pdf=None
        if req.make_pdf:
            exe=shutil.which('libreoffice') or shutil.which('soffice')
            if not exe:raise HTTPException(503,'Conversor PDF no instalado')
            try:subprocess.run([exe,'-env:UserInstallation='+ (d/'profile').as_uri(),'--headless','--convert-to','pdf','--outdir',str(d),str(out)],check=True,capture_output=True,timeout=90)
            except (subprocess.SubprocessError,OSError):raise HTTPException(503,'Conversión PDF fallida')
            pdf=out.with_suffix('.pdf')
            if not pdf.is_file() or not pdf.stat().st_size:raise HTTPException(503,'PDF no generado')
        enc=lambda p:base64.b64encode(p.read_bytes()).decode('ascii')
        return {'ok':True,'template_key':req.template_key,'group_id':req.group_id,'status':'BORRADOR_SIN_FIRMAS','release_allowed':False,'unresolved_tokens':[],'docx_filename':out.name,'docx_base64':enc(out),'pdf_generated':bool(pdf),'pdf_filename':pdf.name if pdf else None,'pdf_base64':enc(pdf) if pdf else None}

app=FastAPI(title='Graduate EPG Word',version='2.0.0')
@app.get('/health')
def health():
    missing=[k for k,v in TEMPLATES.items() if not (TEMPLATE_DIR/v).is_file()]
    ready=not missing and bool(os.getenv('EPG_API_KEY')) and bool(shutil.which('libreoffice') or shutil.which('soffice'))
    if not ready:raise HTTPException(503,{'ready':False,'missing_templates':missing,'auth_configured':bool(os.getenv('EPG_API_KEY'))})
    return {'ok':True,'ready':True,'templates':len(TEMPLATES),'mode':'draft_only'}
@app.post('/v1/word/render')
@app.post('/v2/word/render')
def endpoint(req:RenderRequest,x_api_key:str=Header(default='')):
    key=os.getenv('EPG_API_KEY','')
    if not key:raise HTTPException(503,'Servicio sin clave configurada')
    if not hmac.compare_digest(key,x_api_key):raise HTTPException(401,'No autorizado')
    return render(req)
