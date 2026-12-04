import os
print(os.path.getsize('original_pca.py'))
with open('original_pca.py', 'rb') as f:
    print(f.read(4))

# Try different encodings
for enc in ['utf-8', 'utf-16', 'utf-16-le', 'utf-16-be', 'latin-1']:
    try:
        with open('original_pca.py', 'r', encoding=enc) as f:
            content = f.read(100)
        print(f"{enc}: OK - {content[:50]}")
    except Exception as e:
        print(f"{enc}: FAILED - {e}")
