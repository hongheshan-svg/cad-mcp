"""Save a native model with its initial FreeCAD view visibility."""
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile


def save_model(doc, path, visible_objects):
    doc.saveAs(path)
    with ZipFile(path, "a", compression=ZIP_DEFLATED) as archive:
        if "GuiDocument.xml" in archive.namelist():
            return
        # FreeCAD initializes view providers as hidden during restore. A file
        # saved without the GUI needs these records to show its model on open.
        document = ET.Element("Document", {"SchemaVersion": "1"})
        view_data = ET.SubElement(document, "ViewProviderData", {"Count": str(len(visible_objects))})
        for obj in visible_objects:
            provider = ET.SubElement(view_data, "ViewProvider", {"name": obj.Name})
            properties = ET.SubElement(provider, "Properties", {"Count": "1", "TransientCount": "0"})
            visibility = ET.SubElement(properties, "Property", {"name": "Visibility", "type": "App::PropertyBool"})
            ET.SubElement(visibility, "Bool", {"value": "true"})
        ET.SubElement(document, "Camera", {"settings": ""})
        archive.writestr("GuiDocument.xml", ET.tostring(document, encoding="utf-8", xml_declaration=True))
