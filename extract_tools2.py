import re
with open('original_pca.py', 'r', encoding='utf-16') as f:
    content = f.read()
match = re.search(r'TOOLS = \{(.*?)\n\}', content, re.DOTALL)
if match:
    original_tools = match.group(0)
    keys = re.findall(r'"([^"]+)":', original_tools)
    print(f'Original TOOLS count: {len(keys)}')
    print('Original TOOLS keys:', sorted(keys))
else:
    print("TOOLS not found in original")

# Also check current pc_assistant TOOLS
import pc_assistant
print(f'Current pc_assistant TOOLS count: {len(pc_assistant.TOOLS)}')
print('Current pc_assistant TOOLS keys:', sorted(pc_assistant.TOOLS.keys()))

# Find missing keys
original_keys = set(keys) if 'keys' in locals() else set()
current_keys = set(pc_assistant.TOOLS.keys())
missing = original_keys - current_keys
extra = current_keys - original_keys
print(f'Missing keys: {sorted(missing)}')
print(f'Extra keys: {sorted(extra)}')