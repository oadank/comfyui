# -*- coding: utf-8 -*-
"""读 ComfyUI PNG 里内嵌的 workflow/prompt 元数据，检查有没有 LoraLoader 节点。"""
import sys, json, struct


def read_text_chunks(path):
    out = {}
    with open(path, 'rb') as f:
        sig = f.read(8)
        if sig[:4] != b'\x89PNG':
            return out
        while True:
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            ln, typ = struct.unpack('>I4s', hdr)
            data = f.read(ln)
            f.read(4)
            if typ in (b'tEXt', b'iTXt'):
                if typ == b'tEXt':
                    if b'\x00' in data:
                        k, v = data.split(b'\x00', 1)
                        out[k.decode('latin-1')] = v.decode('latin-1')
                else:
                    try:
                        # iTXt: keyword\0 compflag\0 compmethod\0 lang\0 trans\0 text
                        parts = data.split(b'\x00', 5)
                        if len(parts) == 6:
                            out[parts[0].decode('latin-1')] = parts[5].decode('utf-8', 'replace')
                    except Exception:
                        pass
            if typ == b'IEND':
                break
    return out


def scan(path):
    ch = read_text_chunks(path)
    print('=' * 60)
    print('FILE:', path)
    print('chunks:', list(ch.keys()))
    # UI 格式 workflow
    if 'workflow' in ch:
        try:
            wf = json.loads(ch['workflow'])
            nodes = wf.get('nodes') or []
            loras = []
            for n in nodes:
                t = n.get('type', '')
                if 'Lora' in t or 'LoRA' in t:
                    wv = n.get('widgets_values')
                    loras.append((n.get('id'), t, wv))
            print('  UI nodes=%d  LoRA节点=%d' % (len(nodes), len(loras)))
            for x in loras:
                print('    ', x)
            # 采样器
            for n in nodes:
                if n.get('type') in ('KSampler', 'KSamplerAdvanced'):
                    print('  sampler id=%s type=%s wv=%s' % (n.get('id'), n.get('type'), n.get('widgets_values')))
                    break
            # 提示词节点
            for n in nodes:
                if n.get('type') in ('CLIPTextEncode',):
                    wv = n.get('widgets_values')
                    s = (wv[0] if wv else '')[:160]
                    print('  CLIP[%s]: %s' % (n.get('id'), s.replace('\n', ' ')))
        except Exception as e:
            print('  workflow parse err:', e)
    # API 格式 prompt
    if 'prompt' in ch:
        try:
            pr = json.loads(ch['prompt'])
            loras = [(k, v.get('class_type'), v.get('inputs')) for k, v in pr.items()
                     if 'Lora' in str(v.get('class_type', ''))]
            print('  API 节点=%d  LoRA节点=%d' % (len(pr), len(loras)))
            for x in loras:
                print('    ', x)
        except Exception as e:
            print('  prompt parse err:', e)


if __name__ == '__main__':
    for p in sys.argv[1:]:
        scan(p)
