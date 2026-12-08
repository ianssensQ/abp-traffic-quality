"""Очищает автора и последнего редактора в docx. Использование: python clean_meta.py file.docx ..."""
import re, sys, zipfile, shutil, os
for path in sys.argv[1:]:
    tmp = path + ".tmp"
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename in ("docProps/core.xml", "docProps/app.xml"):
                s = data.decode("utf-8")
                s = re.sub(r"<dc:creator>[^<]*</dc:creator>", "<dc:creator></dc:creator>", s)
                s = re.sub(r"<cp:lastModifiedBy>[^<]*</cp:lastModifiedBy>", "<cp:lastModifiedBy></cp:lastModifiedBy>", s)
                s = re.sub(r"<Company>[^<]*</Company>", "<Company></Company>", s)
                s = re.sub(r"<Manager>[^<]*</Manager>", "<Manager></Manager>", s)
                data = s.encode("utf-8")
            zout.writestr(item, data)
    shutil.move(tmp, path)
    print("cleaned", os.path.basename(path))
