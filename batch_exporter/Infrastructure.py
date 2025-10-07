#
#  SPDX-License-Identifier: GPL-3.0-or-later
#

import re
from collections import OrderedDict
from functools import partial
from itertools import groupby, product, starmap, tee
from pathlib import Path

from krita import Krita
from PyQt5.QtCore import QSize, qDebug
from PyQt5.QtGui import QColor, QImage, QPainter, QTransform

from .Utils import flip, kickstart
from .Utils.Export import exportPath, sanitize
from .Utils.Tree import path, pathFS

RE_QUOTED_PATH = re.compile(r'p="(.*?)"\s*')
KI = Krita.instance()


def nodeToImage(wnode):
    """
    Returns a QImage 8-bit sRGB with parent transform masks applied
    """
    def log(msg):
        """Helper to log messages to Krita's Script Output docker"""
        qDebug(msg + "\n")

    try:
        if not wnode or not wnode.node:
            raise ValueError("Invalid node provided to nodeToImage")
    
        if not wnode.isExportable():
            raise ValueError(f"Node {wnode.node.name()} is not exportable")
        
        [x, y, w, h] = wnode.bounds
        log(f"Processing node: {wnode.node.name()}")
        log(f"Node type: {wnode.node.type()}")
        SRGB_PROFILE = "sRGB-elle-V2-srgbtrc.icc"        

        is_srgb = (
            wnode.node.colorModel() == "RGBA"
            and wnode.node.colorDepth() == "U8"
            and wnode.node.colorProfile().lower() == SRGB_PROFILE.lower()
        )
        
        parent = wnode.parent
        temp_node = wnode.node.duplicate()
        if not is_srgb:
            temp_node.setColorSpace("RGBA", "U8", SRGB_PROFILE)

        # Get the base layer image first
        pixel_data = temp_node.projectionPixelData(x, y, w, h).data()
        result_image = QImage(pixel_data, w, h, QImage.Format_ARGB32)
        
        # Apply parent group alpha/masks as an overlay
        log(f"DEBUG: Checking parent masks for node: {wnode.node.name()}")
        if parent and parent.isGroupLayer() and parent.hasMasks():
            parent_masks = [child for child in parent.children 
                           if child.isTransparencyMask()]
            log(f"DEBUG: Found {len(parent_masks)} relevant masks - applying parent alpha as overlay")
            
            if parent_masks:
                try:
                    # Get the parent group's projection (which includes mask effects)
                    parent_pixel_data = parent.node.projectionPixelData(x, y, w, h).data()
                    parent_image = QImage(parent_pixel_data, w, h, QImage.Format_ARGB32)
                    
                    # Create a new image for the masked result
                    masked_result = QImage(w, h, QImage.Format_ARGB32)
                    masked_result.fill(QColor(0, 0, 0, 0))  # Start transparent
                    
                    painter = QPainter(masked_result)
                    # Draw the original layer
                    painter.drawImage(0, 0, result_image)
                    
                    # Apply the parent's alpha as a mask using DestinationIn blend mode
                    painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
                    painter.drawImage(0, 0, parent_image)
                    painter.end()
                    
                    result_image = masked_result
                    log(f"Successfully applied parent alpha as overlay mask")
                    
                except Exception as e:
                    log(f"ERROR applying parent alpha overlay: {e}")
                    # result_image remains as the original layer if masking fails
            
        temp_node.remove()
                

        # Get and apply parent transform masks to the result image
        #   Check if the parent is a group layer and has transform masks
        if parent and parent.isGroupLayer() and parent.hasTransformMasks():
            for child in parent.children:
                if child.isTransformMask():
                    log(f"Applying transform from: {child.node.name()}")
                    transform = child.node.finalAffineTransform()
                    if transform:
                        transformed = QImage(w, h, QImage.Format_ARGB32)
                        transformed.fill(QColor(0, 0, 0, 0))  # Start transparent
                        
                        painter = QPainter(transformed)
                        painter.setTransform(transform, True)
                        painter.drawImage(0, 0, result_image)  # Draw original once
                        painter.end()
                        
                        result_image = transformed # Update the result image for next transform
        
        return result_image
        # Below: commented out code for future reference
        # Create working node
        # temp_node = wnode.node.duplicate()
        # painter = QPainter(temp_node)
        # if not temp_node:
        #     raise ValueError(f"Failed to duplicate node {wnode.node.name()}")
        
        # log(f"Duplicated node: {temp_node.name()}")
        # if not is_srgb:
        #     temp_node.setColorSpace("RGBA", "U8", SRGB_PROFILE)

        # # Get and apply parent transform masks
        # parent = wnode.parent
        # parent = wnode.parent
        # if parent and parent.isGroupLayer() and parent.hasMasks():
        #     log(f"Parent group: {parent.node.name()}")
        #     # Add masks from parent to temp node
        #     for child in parent.children:
        #         if child.isMask():
        #             log(f"Found mask: {child.node.name()} of type {child.node.type()}")
        #             mask_copy = child.node.duplicate()
        #             success = temp_node.addChildNode(mask_copy, None)
        #             if not success:
        #                 log(f"Failed to add mask {mask_copy.name()} to node {temp_node.name()}")
        #             log(f"Added mask {mask_copy.name()}: {'Success' if success else 'Failed'}")

        # Get bounds after transforms
        # bounds = wnode.bounds()
        # x, y, w, h = bounds.x(), bounds.y(), bounds.width(), bounds.height()
        

        # return QImage(pixel_data, w, h, QImage.Format_ARGB32)
    except Exception as e:
        log(f"Failed to convert node to image: {e}")
        raise

def expandAndFormat(img, margin=0, is_jpg=False):
    """
    Draws the image with transparent background if `is_jpg == False`, otherwise with a white background.
    It's done in a single function, to avoid creating extra images
    """
    if not margin and not is_jpg:
        return img
    corner = QSize(margin, margin)
    white = QColor(255, 255, 255) if is_jpg else QColor(255, 255, 255, 0)
    canvas = QImage(
        img.size() + corner * 2, QImage.Format_RGB32 if is_jpg else QImage.Format_ARGB32
    )
    canvas.fill(white)
    p = QPainter(canvas)
    p.drawImage(margin, margin, img)
    return canvas


class WNode:
    """
    Wrapper around Krita's Node class, that represents a layer.
    Adds support for export metadata and methods to export the layer
    based on its metadata.
    See the meta property for a list of supported metadata.
    """

    def __init__(self, cfg, node):
        self.cfg = cfg
        self.node = node

    def __bool__(self):
        return bool(self.node)

    @property
    def name(self):
        a = self.cfg["delimiters"]["assign"]
        name = self.node.name().strip()
        name = RE_QUOTED_PATH.sub("", name)
        name = name.split()
        name = filter(lambda n: a not in n, name)
        name = "_".join(name)
        return sanitize(self.cfg, name)

    @property
    def meta(self):
        a, s = self.cfg["delimiters"].values()
        meta = {}

        name = self.node.name().strip()
        if len(path := RE_QUOTED_PATH.findall(name)) == 1:
            meta["p"] = path

        for m in RE_QUOTED_PATH.sub("", name).split():
            data = m.split(a)

            if len(data) == 2:
                k, v = data[0], data[1].split(s)
                parser = int if k == "m" else float if k == "s" else lambda x: x
                meta[k] = list(map(parser, v))

        return meta

    def meta_safe_get(self, key):
        return self.meta.get(key, self.cfg["meta"][key])

    @property
    def inherit(self):
        return self.meta_safe_get("i")[0].lower() not in ["false", "no"]

    @property
    def path(self):
        return self.meta_safe_get("p")[0]

    @property
    def coa(self):
        return self.meta_safe_get("c")[0]

    @property
    def trim(self):
        return False
        # trim = self.meta_safe_get("t")
        #
        # if trim[0].lower() in ["false", "no"]:
        #     return False
        # else:
        #     return trim

    @property
    def parent(self):
        return WNode(self.cfg, self.node.parentNode())

    @property
    def children(self):
        return [WNode(self.cfg, n) for n in self.node.childNodes()]

    @property
    def type(self):
        return self.node.type()

    @property
    def position(self):
        return self.bounds[0], self.bounds[1]

    @property
    def bounds(self):
        bounds = KI.activeDocument().bounds() if self.trim == False else self.node.bounds()
        return bounds.x(), bounds.y(), bounds.width(), bounds.height()

    @property
    def size(self):
        return self.bounds[2], self.bounds[3]

    def hasDestination(self):
        return "d=" in self.node.name()

    def isExportable(self):
        return (
            self.isPaintLayer() or self.isGroupLayer() or self.isFileLayer() or self.isVectorLayer()
            or self.isCloneLayer()
        )  # yapf: disable

    def isMarked(self):
        return "e=" in self.node.name()

    def isLayer(self):
        return "layer" in self.type

    def isMask(self):
        return "mask" in self.type

    def isPaintLayer(self):
        return self.type == "paintlayer"

    def isGroupLayer(self):
        return self.type == "grouplayer"

    def isFileLayer(self):
        return self.type == "filelayer"

    def isFilterLayer(self):
        return self.type == "filterlayer"

    def isFillLayer(self):
        return self.type == "filllayer"

    def isCloneLayer(self):
        return self.type == "clonelayer"

    def isVectorLayer(self):
        return self.type == "vectorlayer"

    def isTransparencyMask(self):
        return self.type == "transparencymask"

    def isFilterMask(self):
        return self.type == "filtermask"

    def isTransformMask(self):
        return self.type == "transformmask"

    def isSelectionMask(self):
        return self.type == "selectionmask"

    def isColorizeMask(self):
        return self.type == "colorizemask"

    def hasMasks(self):
        """Returns True if the node has any mask layers"""
        return any(child.isMask() for child in self.children)

    # You can also check for specific mask types:
    def hasTransparencyMasks(self):
        """Returns True if the node has any transparency masks"""
        return any(child.isTransparencyMask() for child in self.children)

    def hasFilterMasks(self):
        """Returns True if the node has any filter masks"""
        return any(child.isFilterMask() for child in self.children)
   
    def hasTransformMasks(self):
        """Returns True if the node has any transform masks"""
        return any(child.isTransformMask() for child in self.children)


    def inheritedMetadata(self):
        non_export_parents = filter(lambda n: n.parent and not n.isMarked(), path(self))
        inherited_meta = {}

        for p in non_export_parents:
            if not p.inherit:
                inherited_meta = {}
            inherited_meta.update(p.meta.items())

        return inherited_meta

    def rename(self, pattern):
        """
        Renames the layer, scanning for patterns in the user's input trying to preserve metadata.
        Patterns have the form meta_name=value,
        E.g. s=50,100 to tell the tool to export two copies of the layer at 50% and 100% of its size
        This function will only replace or update corresponding metadata.
        If the rename string starts with a name, the layer's name will change to that.
        """
        patterns = pattern.strip().split()
        a = self.cfg["delimiters"]["assign"]

        patterns = map(partial(flip(str.split), a), patterns)

        success, patterns = tee(patterns)
        success = map(lambda p: len(p) == 2, success)
        if not all(success):
            raise ValueError("malformed pattern.")

        key = lambda p: p[0] in self.cfg["meta"].keys()
        patterns = sorted(patterns, key=key)
        patterns = groupby(patterns, key)

        newName = self.node.name()
        for k, ps in patterns:
            for p in ps:
                how = (
                    "replace"
                    if k is False
                    else "add"
                    if p[1] != "" and "{}{}".format(p[0], a) not in newName
                    else "subtract"
                    if p[1] == ""
                    else "update"
                )
                pat = (
                    p
                    if how == "replace"
                    else (r"$", r" {}{}{}".format(p[0], a, p[1]))
                    if how == "add"
                    else (
                        r"\s*({}{})[\w,/.]+\s*".format(p[0], a),
                        " " if how == "subtract" else r" \g<1>{} ".format(p[1]),
                    )
                )
                newName = re.sub(pat[0], pat[1], newName).strip()
        self.node.setName(newName)

    def save(self, dirname=""):
        """
        Transform Node to a QImage
        processes the image, names it based on metadata, and saves the image to the disk.
        """
        img = nodeToImage(self)
        meta = self.cfg["meta"].copy()

        if self.inherit:
            meta.update(self.inheritedMetadata())

        meta.update(self.meta)

        margin, scale = meta["m"], meta["s"]
        extension, path = meta["e"], meta["p"][0]

        dirPath = (
            exportPath(self.cfg, path, dirname, userDefined=True)
            if path
            else exportPath(self.cfg, pathFS(self.parent), dirname, userDefined=False)
        )
        dirPath.mkdir(parents=True, exist_ok=True)

        def appendName(path, name, scale, margin, extension):
            """
            Appends a formatted name to the path argument
            Returns the full path with the file
            """
            meta_s = self.cfg["meta"]["s"][0]
            out = name
            out += "_@{}x".format(scale / 100) if scale != meta_s else ""
            out += "_m{:03d}".format(margin) if margin else ""
            out += "." + extension
            out = path / out
            return out.as_posix()

        it = product(scale, margin, extension)
        # Below: scale for scale, margin for margin, extension for extension
        it = starmap(
            lambda scale, margin, extension: (
                scale,
                margin,
                extension,
                appendName(dirPath, self.name, scale, margin, extension),
            ),
            it,
        )
        it = starmap(
            lambda scale, margin, extension, path: (
                [int(1e-2 * wh * scale) for wh in self.size],
                100 - scale != 0,
                margin,
                extension,
                path,
            ),
            it,
        )
        it = starmap(
            lambda width_height, should_scale, margin, extension, path: (
                img.smoothScaled(*width_height) if should_scale else img,
                margin,
                extension in ("jpg", "jpeg"),
                path,
            ),
            it,
        )
        it = starmap(
            lambda image, margin, is_jpg, path: (
                expandAndFormat(image, margin, is_jpg=is_jpg),
                path,
                is_jpg,
            ),
            it,
        )
        it = starmap(lambda image, path, is_jpg: image.save(path, quality=90 if is_jpg else -1), it)
        kickstart(it)

    def saveCOA(self, dirname=""):
        img = nodeToImage(self)
        meta = self.cfg["meta"].copy()
        meta.update(self.meta)
        path, extension = "", meta["e"]

        dirPath = (
            exportPath(self.cfg, path, dirname, userDefined=True)
            if path
            else exportPath(self.cfg, pathFS(self.parent), dirname, userDefined=False)
        )
        dirPath.mkdir(parents=True, exist_ok=True)
        ext = extension[0]
        path = "{}{}".format(dirPath / self.name, ".{e}")
        path = path.format(e=ext)
        is_jpg = ext in ("jpg", "jpeg")
        if is_jpg:
            img = expandAndFormat(img, is_jpg=is_jpg)
        img.save(path, quality=90 if is_jpg else -1)

        return path

    def saveCOASpriteSheet(self, dirname=""):
        """
        Generate a vertical sheet of equally sized frames
        Each child of self is pasted to a master sheet
        """
        images = self.children
        tiles_x, tiles_y = 1, len(images)  # Length of vertical sheet
        image_width, image_height = self.size  # Target frame size
        sheet_width, sheet_height = (image_width, image_height * tiles_y)  # Sheet dimensions

        sheet = QImage(sheet_width, sheet_height, QImage.Format_ARGB32)
        sheet.fill(QColor(255, 255, 255, 0))
        painter = QPainter(sheet)

        p_coord_x, p_coord_y = self.position
        for count, image in enumerate(images):
            coord_x, coord_y = image.position
            coord_rel_x, coord_rel_y = coord_x - p_coord_x, coord_y - p_coord_y

            painter.drawImage(
                coord_rel_x, image_height * count + coord_rel_y, nodeToImage(image),
            )

        meta = self.cfg["meta"].copy()
        meta.update(self.meta)
        path, extension = "", meta["e"]

        dirPath = (
            exportPath(self.cfg, path, dirname, userDefined=True)
            if path
            else exportPath(self.cfg, pathFS(self.parent), dirname, userDefined=False)
        )
        dirPath.mkdir(parents=True, exist_ok=True)
        path = "{}{}".format(dirPath / self.name, ".{e}")
        path = path.format(e=extension[0])
        is_jpg = extension in ("jpg", "jpeg")
        if is_jpg:
            sheet = expandAndFormat(sheet, is_jpg=True)
        sheet.save(path, quality=90 if is_jpg else -1)

        return path, {"tiles_x": tiles_x, "tiles_y": tiles_y}
