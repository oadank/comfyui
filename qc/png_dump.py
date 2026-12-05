# -*- coding: utf-8 -*-
"""导出 ComfyUI PNG 内嵌的完整 API 工作流关键参数：分辨率/steps/cfg/seed/提示词。"""
import sys, json
from png_wf import read_text_chunks


def dump(path):
    ch = read_text_chunks(path)
    pr = json.loads(ch.get('prompt', '{}'))
    print('#' * 70)
    print('FILE:', path.split('/')[-1])
    for k, v in pr.items():
        ct = v.get('class_type')
        inp = v.get('inputs') or {}
        if 'Lora' in ct:
            print('  [%s] %-22s %-52s %.2f' % (k, ct, inp.get('lora_name', '').split('/')[-1], inp.get('strength_model', 0)))
        elif ct in ('EmptyLatentImage', 'EmptySD3LatentImage'):
            print('  [%s] %-22s %sx%s' % (k, ct, inp.get('width'), inp.get('height')))
        elif ct in ('KSampler', 'KSamplerAdvanced'):
            print('  [%s] %-22s steps=%s cfg=%s sampler=%s sched=%s denoise=%s seed=%s' % (
                k, ct, inp.get('steps'), inp.get('cfg'), inp.get('sampler_name'),
                inp.get('scheduler'), inp.get('denoise'), inp.get('seed') or inp.get('noise_seed')))
        elif ct == 'CLIPTextEncode':
            t = str(inp.get('text', '')).replace('\n', ' ')
            print('  [%s] CLIP(%d字): %s' % (k, len(t), t[:400]))
        elif ct == 'CheckpointLoaderSimple':
            print('  [%s] %-22s %s' % (k, ct, inp.get('ckpt_name')))
        elif ct == 'UNETLoader':
            print('  [%s] %-22s %s' % (k, ct, inp.get('unet_name')))
        elif ct == 'ModelSamplingAuraFlow' or ct == 'AuraFlow':
            print('  [%s] %-22s %s' % (k, ct, inp.get('shift')))
        elif ct == 'SaveImage' or ct == 'SaveImageAdvanced':
            print('  [%s] %-22s %s' % (k, ct, inp.get('filename_prefix')))


if __name__ == '__main__':
    for p in sys.argv[1:]:
        dump(p)
