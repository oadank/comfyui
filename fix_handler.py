import re

with open(r'C:\D\opt\comfyui\server.py', encoding='utf-8') as f:
    lines = f.readlines()

# Find method boundaries
start = None
end = None
for i, l in enumerate(lines):
    if 'def _handle_comfyui_workflow' in l:
        start = i
    elif start is not None and l.strip().startswith('def ') and 'def _handle' not in l and i > start:
        end = i
        break

print(f'Method at lines {start+1} to {end}')

new_method = '''    def _handle_comfyui_workflow(self, body):
        """ComfyUI workflow proxy: POST /prompt
        Receives simplified workflow from moha -> detects type -> replaces with 8090 full template -> forwards to XDN"""
        try:
            wf = body.get('prompt', {})
            class_types = set()
            for n in wf.values():
                if n and n.get('class_type'):
                    class_types.add(n['class_type'])
            # Extract prompt
            prompt_text = ''
            for n in wf.values():
                if n and n.get('class_type') == 'CR Prompt Text':
                    prompt_text = n.get('inputs', {}).get('prompt', '')
                    break
                if n and n.get('class_type') == 'CLIPTextEncode':
                    prompt_text = n.get('inputs', {}).get('text', '')
                    break
            # Detect type -> select full template
            is_video = any('H3' in c or 'Video' in c for c in class_types)
            if is_video:
                tpl = 'minimax_h3\\uff08\\u6587\\u751f\\u89c6\\u9891\\uff09.json'
            elif 'z_image' in str(wf).lower() or 'lumina2' in str(wf):
                tpl = 'Z-IMAGE\\u6587\\u751f\\u56fe.json'
            elif 'qwen_image' in str(wf).lower():
                tpl = 'QW_image2.1-\\u6587\\u751f\\u56fe.json'
            else:
                tpl = 'Krea2 Turbo-\\u6587\\u751f\\u56fe.json'
            # Build full workflow from template
            import template_engine
            ui, path = template_engine.load_template(tpl)
            if ui:
                params = {'prompt': prompt_text} if prompt_text else {}
                result = template_engine.ui_to_api(ui, params=params, save_prefix='moha_gen')
                api_wf = result[0] if isinstance(result, tuple) else result
                if api_wf:
                    body['prompt'] = api_wf
            # Forward to XDN
            import urllib.request
            fwd_body = json.dumps(body).encode()
            req = urllib.request.Request(
                config.COMFY_URL + '/prompt',
                data=fwd_body,
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    result = json.loads(resp.read())
                    self._send(200, result)
            except urllib.error.HTTPError as e:
                err_body = e.read().decode()
                self._send(e.code, json.loads(err_body) if err_body else {'error': str(e)})
        except Exception as e:
            self._send(500, {'error': {'message': str(e)}})

'''

new_lines = lines[:start] + [new_method] + lines[end:]
with open(r'C:\D\opt\comfyui\server.py', 'w', encoding='utf-8') as f:
    f.writelines(new_lines)
print(f'Replaced {end-start} lines with clean method')
