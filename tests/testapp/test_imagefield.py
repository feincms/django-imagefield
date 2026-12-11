import io
import multiprocessing as mp
import os
import pickle
import re
import sys
import time
from unittest import skipIf
from unittest.mock import PropertyMock, patch

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core import serializers
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.core.management import call_command
from django.db import models
from django.test import Client, TransactionTestCase
from django.test.utils import isolate_apps, override_settings
from django.urls import reverse
from PIL import Image, ImageCms

from imagefield.avif import avif
from imagefield.fields import (
    IMAGEFIELDS,
    Context,
    ImageField,
    ImageFieldFile,
    _SealableAttribute,
)
from imagefield.webp import webp
from imagefield.widgets import PREVIEW, processed_url
from testapp.models import (
    Model,
    ModelWithOptional,
    NullableImage,
    ProxyModel,
    SlowStorageImage,
    WebsafeImage,
    slow_storage,
)
from testapp.utils import BaseTest, contents, openimage


class Test(BaseTest):
    def login(self):
        self.user = User.objects.create_superuser("admin", "admin@test.ch", "blabla")
        client = Client()
        client.force_login(self.user)
        return client

    def test_model(self):
        """Behavior of model with ImageField(blank=False)"""
        m = Model.objects.create(image="python-logo.png")

        client = self.login()
        response = client.get(reverse("admin:testapp_model_change", args=(m.id,)))

        self.assertContains(response, 'value="0.5x0.5"')
        self.assertContains(response, 'src="/static/imagefield/ppoi.js"')
        self.assertContains(response, '<div class="imagefield" data-ppoi-id="id_ppoi">')

        self.assertContains(
            response,
            '<img class="imagefield-preview-image"'
            ' src="/media/__processed__/beb/87e/python-logo-6e3df744dc82.png"'
            ' alt=""/>',
        )

    def test_proxy_model(self):
        """Proxy models should also automatically process images"""

        ProxyModel.objects.create(image="python-logo.png")
        self.assertEqual(
            contents("__processed__"),
            ["python-logo-24f8702383e7.png", "python-logo-e6a99ea713c8.png"],
        )

    def test_no_ppoi_admin(self):
        client = self.login()
        m = NullableImage.objects.create(image="python-logo.png")
        response = client.get(
            reverse("admin:testapp_nullableimage_change", args=(m.id,))
        )
        self.assertContains(response, 'data-ppoi-id=""')

    def test_assign_false_clears_image(self):
        """Assigning ``False`` (the cleared value of ClearableFileInput) works"""
        m = ModelWithOptional.objects.create(image="python-logo.png")
        m.image = False
        m.save()
        self.assertEqual(m.image.name, "")
        m.refresh_from_db()
        self.assertEqual(m.image.name, "")
        self.assertIsNone(m.image_width)

    def test_preview_for_new_upload(self):
        """The preview markup and JS is there before an image has been saved"""
        client = self.login()
        response = client.get("/admin/testapp/model/add/")
        self.assertContains(response, 'src="/static/imagefield/ppoi.js"')
        self.assertContains(response, '<div class="imagefield" data-ppoi-id="id_ppoi">')
        self.assertContains(
            response,
            '<div class="imagefield-preview" hidden>'
            '<img class="imagefield-preview-image" src="data:," alt=""/>',
        )

        # Media is also added for image fields without a PPOI field
        response = client.get("/admin/testapp/nullableimage/add/")
        self.assertContains(response, 'src="/static/imagefield/ppoi.js"')
        self.assertContains(response, '<div class="imagefield" data-ppoi-id="">')

    def test_model_with_optional(self):
        """Behavior of model with ImageField(blank=True)"""
        client = self.login()
        response = client.get("/admin/testapp/modelwithoptional/add/")
        self.assertContains(response, 'src="/static/imagefield/ppoi.js"')

        m = ModelWithOptional.objects.create()
        response = client.get(
            reverse("admin:testapp_modelwithoptional_change", args=(m.id,))
        )
        self.assertContains(
            response,
            '<input type="file" name="image" id="id_image" accept="image/*"/>',
            html=True,
        )

    def test_upload(self):
        """Adding and updating images creates thumbs"""
        client = self.login()
        self.assertEqual(contents("__processed__"), [])

        with openimage("python-logo.png") as f:
            response = client.post(
                "/admin/testapp/model/add/", {"image": f, "ppoi": "0.5x0.5"}
            )
            self.assertRedirects(response, "/admin/testapp/model/")

        self.assertEqual(
            contents("__processed__"),
            ["python-logo-24f8702383e7.png", "python-logo-e6a99ea713c8.png"],
        )

        m = Model.objects.get()
        self.assertTrue(m.image.name)
        self.assertEqual(
            m.image.thumb, "/media/__processed__/02a/a9e/python-logo-24f8702383e7.png"
        )
        with self.assertRaises(AttributeError) as cm:
            _read = m.image.not_exists

        self.assertEqual(
            "Attribute 'not_exists' on 'testapp.Model.image' unknown", str(cm.exception)
        )

        response = client.post(
            reverse("admin:testapp_model_change", args=(m.pk,)),
            {"image": "", "ppoi": "0x0"},
        )
        self.assertRedirects(response, "/admin/testapp/model/")
        self.assertEqual(
            contents("__processed__"),
            [
                "python-logo-096bade32f42.png",
                "python-logo-24f8702383e7.png",
                "python-logo-2f5189af7eb3.png",
                "python-logo-e6a99ea713c8.png",
            ],
        )

    def test_upload_does_not_close_in_memory_file(self):
        """
        Image validation must not close the InMemoryUploadedFile's BytesIO.

        Pillow's PNG decoder calls close() on whatever file-like object it
        receives (via ImageFile._exclusive_fp).  Without _NonclosingProxy that
        propagates down to the InMemoryUploadedFile's BytesIO, and Django's
        subsequent pre_save → FieldFile.save(name, file.file, save=False) gets
        "I/O operation on closed file".
        """
        with openimage("python-logo.png") as f:
            data = f.read()

        raw = io.BytesIO(data)
        upload = InMemoryUploadedFile(
            raw, "image", "python-logo.png", "image/png", len(data), None
        )

        field = Model._meta.get_field("image")
        field.save_form_data(Model(), upload)

        self.assertFalse(
            raw.closed,
            "InMemoryUploadedFile's BytesIO was closed during _image validation; "
            "_NonclosingProxy must intercept Pillow's close() call",
        )
        raw.seek(0)
        self.assertEqual(raw.read(4), b"\x89PNG")

    def test_autorotate(self):
        """Images are automatically rotated according to EXIF data"""
        field = Model._meta.get_field("image")

        for image in ["Landscape_3.jpg", "Landscape_6.jpg", "Landscape_8.jpg"]:
            m = Model(image="exif-orientation-examples/%s" % image, ppoi="0.5x0.5")
            path = os.path.join(settings.MEDIA_ROOT, m.image.process("desktop"))
            with Image.open(path) as im:
                self.assertEqual(im.size, (300, 225))

            self.assertEqual(len(contents("__processed__")), 1)
            field._clear_generated_files(m)
            self.assertEqual(contents("__processed__"), [])

    def test_cmyk(self):
        """JPEG in CMYK is converted to RGB"""
        field = Model._meta.get_field("image")

        m = Model(image="cmyk.jpg", ppoi="0.5x0.5")
        path = os.path.join(settings.MEDIA_ROOT, m.image.process("desktop"))
        with Image.open(path) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.mode, "RGB")

        self.assertEqual(contents("__processed__"), ["cmyk-e6a99ea713c8.jpg"])
        field._clear_generated_files(m)
        self.assertEqual(contents("__processed__"), [])

    def test_cmyk_with_profile(self):
        """CMYK is converted to sRGB through its embedded profile"""
        field = Model._meta.get_field("image")

        m = Model(image="cmyk-profile.jpg", ppoi="0.5x0.5")
        path = os.path.join(settings.MEDIA_ROOT, m.image.process("desktop"))
        with Image.open(path) as image:
            self.assertEqual(image.mode, "RGB")
            # The CMYK profile doesn't apply to RGB data
            self.assertIsNone(image.info.get("icc_profile"))
            # Cyan through the profile, not the naive (0, 255, 255)
            for actual, expected in zip(
                image.getpixel((5, 5)), (9, 223, 222), strict=True
            ):
                self.assertAlmostEqual(actual, expected, delta=8)

        field._clear_generated_files(m)

    def test_indexed_png(self):
        """PNG with P(alette) is converted to RGBA"""
        field = Model._meta.get_field("image")

        m = Model(image="python-logo-indexed.png", ppoi="0.5x0.5")
        path = os.path.join(settings.MEDIA_ROOT, m.image.process("desktop"))
        with Image.open(path) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.mode, "RGBA")

        self.assertEqual(
            contents("__processed__"), ["python-logo-indexed-e6a99ea713c8.png"]
        )
        field._clear_generated_files(m)
        self.assertEqual(contents("__processed__"), [])

    def test_empty(self):
        """Model without an imagefield does not crash when accessing props"""
        m = Model()
        self.assertEqual(m.image.name, "")
        self.assertEqual(m.image.desktop, "")

    def test_ppoi_reset(self):
        """PPOI field reverts to default when image field is cleared"""
        client = self.login()
        with openimage("python-logo.png") as f:
            response = client.post(
                "/admin/testapp/modelwithoptional/add/",
                {"image": f, "image_ppoi": "0.25x0.25"},
            )
            self.assertRedirects(response, "/admin/testapp/modelwithoptional/")

        m = ModelWithOptional.objects.get()
        self.assertEqual(m.image._ppoi(), [0.25, 0.25])

        response = client.post(
            reverse("admin:testapp_modelwithoptional_change", args=(m.pk,)),
            {"image-clear": "1", "image_ppoi": "0.25x0.25"},
        )

        self.assertRedirects(response, "/admin/testapp/modelwithoptional/")

        m = ModelWithOptional.objects.get()
        self.assertEqual(m.image.name, "")
        self.assertEqual(m.image_ppoi, "0.5x0.5")

    def test_broken(self):
        """Broken images are rejected early"""
        with self.assertRaises((IOError, OSError)):
            Model.objects.create(image="broken.png")

        client = self.login()
        with openimage("broken.png") as f:
            response = client.post(
                "/admin/testapp/model/add/", {"image": f, "ppoi": "0.5x0.5"}
            )

        self.assertContains(
            response,
            "Upload a valid image. The file you uploaded was either"
            " not an image or a corrupted image.",
        )

        with openimage("python-logo.jpg") as f:
            response = client.post(
                "/admin/testapp/model/add/", {"image": f, "ppoi": "0.5x0.5"}
            )
            self.assertRedirects(response, "/admin/testapp/model/")

            f.seek(0)
            with io.BytesIO(f.read()[:-1000]) as buf:
                buf.name = "python-logo.jpg"
                response = client.post(
                    "/admin/testapp/model/add/", {"image": buf, "ppoi": "0.5x0.5"}
                )
                self.assertTrue(
                    re.search(
                        r"image file is truncated \([0-9]+ bytes not processed\)",
                        response.content.decode("utf-8"),
                    )
                )

    def test_no_validate_on_save(self):
        """Broken images are rejected early"""
        with override_settings(IMAGEFIELD_VALIDATE_ON_SAVE=False):
            m = Model(image="broken.png")
            m._skip_generate_files = True
            m.save()  # Doesn't crash

    def test_raw_save(self):
        """Raw saves (loaddata) don't generate files, even for missing images"""
        for image in ["images/does-not-exist.jpg", "python-logo.png"]:
            with self.subTest(image=image):
                data = (
                    '[{"model": "testapp.model", "fields": {"image": "%s",'
                    ' "width": 100, "height": 100, "ppoi": "0.5x0.5"}}]' % image
                )
                for obj in serializers.deserialize("json", data):
                    obj.save()  # Calls save_base(raw=True) like loaddata

                self.assertEqual(contents("__processed__"), [])

        self.assertEqual(Model.objects.count(), 2)

    @override_settings(IMAGEFIELD_VALIDATE_ON_SAVE=False)
    def test_no_validate_on_save_no_duplicates(self):
        """Uploading without validation on save creates a single instance"""
        client = self.login()

        with openimage("python-logo.png") as f:
            response = client.post(
                "/admin/testapp/model/add/", {"image": f, "ppoi": "0.5x0.5"}
            )
            self.assertRedirects(response, "/admin/testapp/model/")

        self.assertEqual(Model.objects.count(), 1)

        m = Model(image="python-logo.png")
        with openimage("python-logo.png") as f:
            m.image.save("python-logo.png", ContentFile(f.read()), save=False)
        self.assertIsNone(m.pk)
        self.assertEqual(Model.objects.count(), 1)

    def test_upload_extension_from_format(self):
        """Uploaded files get the lowercased format name as extension"""
        for source, extension in [
            ("python-logo.jpg", ".jpeg"),
            ("python-logo.tiff", ".tiff"),
            ("python-logo.png", ".png"),
        ]:
            with self.subTest(source=source):
                m = Model()
                with openimage(source) as f:
                    m.image.save("upload.bin", ContentFile(f.read()), save=False)
                self.assertTrue(m.image.name.endswith(extension), m.image.name)
                m.image.delete(save=False)

    def test_no_validate_on_unchanged(self):
        """
        Saving a form without changing the image should not run
        extended validation (not call _image).
        """
        client = self.login()
        m = Model.objects.create(image="python-logo.png")

        with patch.object(
            ImageFieldFile, "_image", new_callable=PropertyMock
        ) as mock_image:
            response = client.post(
                reverse("admin:testapp_model_change", args=(m.pk,)),
                {"ppoi": "0.3x0.3"},
            )
            self.assertRedirects(response, "/admin/testapp/model/")
            self.assertFalse(mock_image.called, "_image should not be accessed")

    def test_no_validate_on_clear(self):
        """
        Clearing an optional image field should not run
        extended validation (not call _image).
        """
        client = self.login()
        m = ModelWithOptional.objects.create(image="python-logo.png")

        with patch.object(
            ImageFieldFile, "_image", new_callable=PropertyMock
        ) as mock_image:
            response = client.post(
                reverse("admin:testapp_modelwithoptional_change", args=(m.pk,)),
                {"image-clear": "1", "image_ppoi": "0.5x0.5"},
            )
            self.assertRedirects(response, "/admin/testapp/modelwithoptional/")
            self.assertFalse(mock_image.called, "_image should not be accessed")
            m.refresh_from_db()
            self.assertFalse(m.image)

    def test_silent_failure(self):
        Model.objects.create(image="python-logo.jpg")
        Model.objects.update(image="broken.png")  # DB-only update
        m = Model.objects.get()

        with self.assertRaisesRegex(Exception, "cannot identify image file"):
            m.image.process("desktop")

        with override_settings(IMAGEFIELD_SILENTFAILURE=True):
            self.assertEqual(m.image.process("desktop"), "broken.png")

    def test_cmyk_validation(self):
        """
        Test that the image verification can handle CMYK images.
        """
        client = self.login()
        with openimage("preview_LoxdQ3U.jpg") as f:
            response = client.post(
                "/admin/testapp/model/add/", {"image": f, "ppoi": "0.5x0.5"}
            )

        self.assertRedirects(response, "/admin/testapp/model/")

    def test_adhoc(self):
        """Ad-hoc processing pipelines may be built and executed"""
        m = Model.objects.create(image="python-logo.jpg")
        self.assertEqual(
            contents("__processed__"),
            ["python-logo-24f8702383e7.jpg", "python-logo-e6a99ea713c8.jpg"],
        )
        self.assertEqual(
            m.image.process([("thumbnail", (20, 20))]),
            "__processed__/d00/898/python-logo-43feb031c1be.jpg",
        )

        # Same result when using a callable as processor spec:
        def spec(fieldfile, context):
            context.processors = [("thumbnail", (20, 20))]

        self.assertEqual(
            m.image.process(spec), "__processed__/d00/898/python-logo-43feb031c1be.jpg"
        )
        self.assertEqual(
            contents("__processed__"),
            [
                "python-logo-24f8702383e7.jpg",
                "python-logo-43feb031c1be.jpg",
                "python-logo-e6a99ea713c8.jpg",
            ],
        )

    def test_adhoc_lowlevel(self):
        """Low-level processing pipelines; no saving of generated images"""
        m = Model.objects.create(image="python-logo.jpg")
        m.image._process(processors=[("thumbnail", (20, 20))])
        # New thumb is not saved; still only "desktop" and "thumbnail" images
        self.assertEqual(
            contents("__processed__"),
            ["python-logo-24f8702383e7.jpg", "python-logo-e6a99ea713c8.jpg"],
        )

    @skipIf(sys.version_info[0] < 3, "time.monotonic only with Python>=3.3")
    def test_fast(self):
        """Loading models and generating URLs is not slowed by storages"""
        # Generate thumbs, cache width/height in DB fields
        SlowStorageImage.objects.create(image="python-logo.jpg")

        slow_storage.slow = True

        start = time.monotonic()
        m = SlowStorageImage.objects.get()
        self.assertEqual(
            m.image.thumb, "/media/__processed__/d00/898/python-logo-10c070f1761f.jpg"
        )
        duration = time.monotonic() - start
        # No opens, no saves
        self.assertTrue(duration < 0.1)

    def test_imagefields(self):
        self.assertEqual(
            {f.field_label for f in IMAGEFIELDS},
            {
                "testapp.model.image",
                "testapp.slowstorageimage.image",
                "testapp.modelwithoptional.image",
                "testapp.nullableimage.image",
                "testapp.websafeimage.image",
            },
        )

    def test_versatileimageproxy(self):
        m = Model.objects.create(image="python-logo.jpg")
        thumb = m.image.thumbnail["20x20"]
        self.assertEqual(
            contents("__processed__"),
            ["python-logo-24f8702383e7.jpg", "python-logo-e6a99ea713c8.jpg"],
        )
        self.assertEqual(thumb.items, ["thumbnail", "20x20"])
        self.assertEqual(
            f"{thumb}", "/media/__processed__/d00/898/python-logo-f26eb6811b04.jpg"
        )
        self.assertEqual(
            contents("__processed__"),
            [
                "python-logo-24f8702383e7.jpg",
                "python-logo-e6a99ea713c8.jpg",
                "python-logo-f26eb6811b04.jpg",
            ],
        )

    def test_processed_url(self):
        cache.clear()
        m = Model.objects.create(image="python-logo.jpg")
        processors = ["default", ("thumbnail", (21, 21))]
        url = processed_url(m.image, processors)
        name = url.removeprefix(settings.MEDIA_URL)
        self.assertTrue(name.startswith("__processed__/"))
        self.assertTrue(m.image.storage.exists(name))

        # The cache remembers that the processed image exists
        with patch.object(m.image.storage, "exists", side_effect=AssertionError):
            self.assertEqual(processed_url(m.image, processors), url)

    def test_processed_url_after_clearing_generated_files(self):
        cache.clear()
        m = Model.objects.create(image="python-logo.jpg")
        processors = ["default", ("thumbnail", (21, 21))]
        name = processed_url(m.image, processors).removeprefix(settings.MEDIA_URL)

        # E.g. the file is overwritten under the same name
        m.image.field._clear_generated_files(m)
        self.assertFalse(m.image.storage.exists(name))
        processed_url(m.image, processors)
        self.assertTrue(m.image.storage.exists(name))

    def test_processed_url_without_image(self):
        m = NullableImage.objects.create()
        self.assertEqual(processed_url(m.image, m.image.field.formats["thumb"]), "")

    def test_processed_url_defaults_to_preview(self):
        cache.clear()
        m = Model.objects.create(image="python-logo.jpg")
        self.assertEqual(processed_url(m.image), processed_url(m.image, PREVIEW))

        m = WebsafeImage.objects.create(image="python-logo.jpg")
        self.assertEqual(
            processed_url(m.image),
            processed_url(m.image, m.image.field.formats["preview"]),
        )

    def test_nullableimage(self):
        m = NullableImage.objects.create()
        m.image.process("thumb")
        self.assertEqual(contents("__processed__"), [])

    def test_already_websafe(self):
        # Same as above!
        WebsafeImage.objects.create(image="python-logo.jpg")
        self.assertEqual(contents("__processed__"), ["python-logo-24f8702383e7.jpg"])

    def test_websafe_force_jpeg(self):
        WebsafeImage.objects.create(image="python-logo.tiff")
        self.assertEqual(contents("__processed__"), ["python-logo-2ebc6e32bcdb.jpg"])

    def _assert_processed_jpeg(self, filename):
        files = contents("__processed__")
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith(".jpg"), files)
        path = next(
            os.path.join(root, files[0])
            for root, _dirs, fnames in os.walk(
                os.path.join(settings.MEDIA_ROOT, "__processed__")
            )
            if files[0] in fnames
        )
        with Image.open(path) as out:
            self.assertEqual(out.format, "JPEG")

    def test_websafe_mpo_with_mpo_extension(self):
        # .mpo extension falls into websafe's else-branch, force_jpeg is added
        WebsafeImage.objects.create(image="python-logo.mpo")
        self._assert_processed_jpeg("python-logo.mpo")

    def test_websafe_mpo_with_jpg_extension(self):
        # MPO file with .jpg extension bypasses force_jpeg in websafe (extension
        # looks safe); Pillow's MPO save still produces valid JPEG output.
        WebsafeImage.objects.create(image="mpo-as-jpeg.jpg")
        self._assert_processed_jpeg("mpo-as-jpeg.jpg")

    @override_settings(
        IMAGEFIELD_FORMATS={
            "testapp.model.image": {
                "webp": webp(["default", ("crop", (20, 20))]),
                "avif": avif(["default", ("crop", (20, 20))]),
            }
        }
    )
    def test_webp_and_avif(self):
        m = Model.objects.create(image="python-logo.jpg")
        self.assertTrue(m.image.webp.endswith(".webp"))
        self.assertTrue(m.image.avif.endswith(".avif"))

        files = contents("__processed__")
        self.assertEqual(len(files), 2)
        for root, _dirs, fnames in os.walk(
            os.path.join(settings.MEDIA_ROOT, "__processed__")
        ):
            for fname in fnames:
                with Image.open(os.path.join(root, fname)) as out:
                    self.assertEqual(out.format, fname.rsplit(".", 1)[1].upper())
                    self.assertEqual(out.size, (20, 20))

    @override_settings(
        IMAGEFIELD_FORMATS={
            "testapp.model.image": {
                "webp": webp(["default", ("thumbnail", (100, 100))]),
                "avif": avif(["default", ("thumbnail", (100, 100))]),
            }
        }
    )
    def test_cmyk_with_profile_to_webp_and_avif(self):
        """WebP and AVIF convert CMYK through its profile, like JPEG"""
        m = Model.objects.create(image="cmyk-profile.jpg")
        for spec in ("webp", "avif"):
            with self.subTest(spec=spec):
                path = os.path.join(settings.MEDIA_ROOT, m.image.process(spec))
                with Image.open(path) as image:
                    self.assertEqual(image.mode, "RGB")
                    # No CMYK profile on RGB data; the AVIF writer adds sRGB
                    if profile := image.info.get("icc_profile"):
                        self.assertEqual(
                            ImageCms.ImageCmsProfile(
                                io.BytesIO(profile)
                            ).profile.xcolor_space,
                            "RGB ",
                        )
                    for actual, expected in zip(
                        image.getpixel((5, 5)), (9, 223, 222), strict=True
                    ):
                        self.assertAlmostEqual(actual, expected, delta=8)

    @override_settings(
        IMAGEFIELD_FORMATS={
            "testapp.model.image": {
                "webp": webp(["default", ("thumbnail", (100, 100))]),
            }
        }
    )
    def test_gray_with_alpha_to_webp(self):
        """Gray images with transparency keep it in WebP"""
        name = "gray-alpha.png"
        Image.new("LA", (50, 50), (128, 100)).save(
            os.path.join(settings.MEDIA_ROOT, name)
        )
        try:
            m = Model.objects.create(image=name)
            path = os.path.join(settings.MEDIA_ROOT, m.image.process("webp"))
            with Image.open(path) as image:
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(image.getpixel((5, 5)), (128, 128, 128, 100))
        finally:
            os.remove(os.path.join(settings.MEDIA_ROOT, name))

    def test_websafe_gif(self):
        WebsafeImage.objects.create(image="python-logo.gif")
        self.assertEqual(contents("__processed__"), ["python-logo-24f8702383e7.gif"])

    def test_callable_preview_spec(self):
        """Callable ``preview`` specs work"""
        client = self.login()
        m = WebsafeImage.objects.create(image="python-logo.gif")
        response = client.get(
            reverse("admin:testapp_websafeimage_change", args=(m.id,))
        )
        self.assertContains(response, 'value="0.5x0.5"')  # Does not crash
        # print(response, response.content.decode("utf-8"))

    @override_settings(IMAGEFIELD_VERSATILEIMAGEPROXY="websafe")
    def test_websafe_versatileimageproxy(self):
        m = WebsafeImage.objects.create(image="python-logo.tiff")
        self.assertEqual(
            "{}".format(m.image.crop["300x300"]),
            "/media/__processed__/639/cca/python-logo-2ebc6e32bcdb.jpg",
        )

    def test_force_does_overwrite(self):
        m = Model(image="python-logo.jpg")
        m.image.process("thumb")
        self.assertEqual(contents("__processed__"), ["python-logo-24f8702383e7.jpg"])
        m.image.process("thumb", force=True)
        self.assertEqual(contents("__processed__"), ["python-logo-24f8702383e7.jpg"])

    def test_completely_bogus(self):
        client = self.login()
        buf = io.BytesIO(b"anything")
        buf.name = "bogus.jpg"
        response = client.post(
            "/admin/testapp/model/add/", {"image": buf, "ppoi": "0.5x0.5"}
        )
        self.assertContains(response, "Upload a valid image.")

    def test_wrong_extension(self):
        client = self.login()
        self.assertEqual(contents("__processed__"), [])

        with openimage("python-logo.png") as f, io.BytesIO() as buf:
            buf.write(f.read())
            buf.seek(0)
            buf.name = "python-logo.gif"
            response = client.post(
                "/admin/testapp/model/add/", {"image": buf, "ppoi": "0.5x0.5"}
            )
            self.assertRedirects(response, "/admin/testapp/model/")

        self.assertEqual(
            contents("__processed__"),
            ["python-logo-24f8702383e7.png", "python-logo-e6a99ea713c8.png"],
        )

    def test_pickle(self):
        """Pickling and unpickling shouldn't crash or produce max recursion errors"""
        m1 = WebsafeImage.objects.create(image="python-logo.jpg")
        m2 = pickle.loads(pickle.dumps(m1))
        self.assertEqual(m1.image, m2.image)

    def test_replacing_keeps_processed_images(self):
        """Replacing the image keeps the old processed images, also when deferred"""
        WebsafeImage.objects.create(image="python-logo.jpg")
        self.assertEqual(contents("__processed__"), ["python-logo-24f8702383e7.jpg"])

        m = WebsafeImage.objects.defer("image").get()
        m.image = "cmyk.jpg"
        m.save()
        self.assertEqual(
            contents("__processed__"),
            ["cmyk-24f8702383e7.jpg", "python-logo-24f8702383e7.jpg"],
        )

    def test_context(self):
        self.assertTrue(isinstance(Context.ppoi, _SealableAttribute))
        self.assertEqual(f"{Context()}", "Context(_is_sealed=False)")

    def test_image_property(self):
        m = Model()
        self.assertIsNone(m.image._image)

    @override_settings(IMAGEFIELD_AUTOGENERATE=set())
    @isolate_apps("testapp")
    def test_no_autogenerate(self):
        class ModelWithOptional(models.Model):
            image = ImageField(
                auto_add_fields=True,
                formats={"thumb": ["default", ("crop", (300, 300))]},
            )

            class Meta:
                app_label = "testapp"

        ModelWithOptional.objects.create(image="python-logo.jpg")
        self.assertEqual(contents("__processed__"), [])

    def test_bogus_without_formats(self):
        with override_settings(IMAGEFIELD_FORMATS={"testapp.model.image": {}}):
            m = Model(image="python-logo.tiff")
            with self.assertRaisesRegex(Exception, "cannot identify image file"):
                m.image.save("stuff.jpg", io.BytesIO(b"anything"), save=True)

        with openimage("python-logo.tiff") as f:
            m = Model()
            m.image.save("stuff.png", ContentFile(f.read()), save=True)

    def test_empty_image(self):
        m = Model()
        with self.assertRaisesRegex(Exception, "cannot identify image file"):
            m.image.save("stuff.png", ContentFile(b""), save=True)

    def test_invalid_ppoi(self):
        m = Model(image="python-logo.png")

        m.ppoi = "abcdef"
        self.assertEqual(m.image._ppoi(), [0.5, 0.5])

        m.ppoi = None
        self.assertEqual(m.image._ppoi(), [0.5, 0.5])

    def test_deletion_cleanup(self):
        """Deleting the image file also deletes processed images"""
        with openimage("python-logo.png") as f:
            m = Model()
            m.image.save("stuff.png", ContentFile(f.read()), save=True)

        self.assertEqual(
            contents("__processed__"),
            ["stuff-24f8702383e7.png", "stuff-e6a99ea713c8.png"],
        )

        m.image.delete()
        self.assertEqual(contents("__processed__"), [])

    def test_custom_widget_with_preview(self):
        """Custom widget can be used while keeping preview functionality"""
        # When specifying a custom widget in formfield(),
        # pass the class not an instance
        field = Model._meta.get_field("image")
        form_field = field.formfield(widget=forms.FileInput)

        # The widget should be wrapped with preview functionality
        self.assertIn("WithPreviewAndPPOI", form_field.widget.__class__.__name__)
        self.assertTrue(hasattr(form_field.widget, "ppoi_field"))

    def test_custom_widget_without_preview(self):
        """Override form field entirely to disable preview functionality"""

        class CustomForm(forms.ModelForm):
            # Override the field entirely to use a plain ImageField
            image = forms.ImageField(widget=forms.FileInput())

            class Meta:
                model = Model
                fields = ["image", "ppoi"]

        form = CustomForm()
        # This should be a plain FileInput without preview functionality
        self.assertIsInstance(form.fields["image"].widget, forms.FileInput)
        self.assertNotIn(
            "WithPreviewAndPPOI", form.fields["image"].widget.__class__.__name__
        )

    def test_custom_widget_via_meta_widgets(self):
        """Using Meta.widgets with a custom widget class"""

        class CustomForm(forms.ModelForm):
            class Meta:
                model = Model
                fields = ["image", "ppoi"]
                # Django's ModelForm will instantiate the widget class,
                # but formfield() expects a class for with_preview_and_ppoi
                widgets = {
                    "image": forms.FileInput,
                }

        form = CustomForm()
        # This should work - the widget gets wrapped with preview functionality
        self.assertIn(
            "WithPreviewAndPPOI", form.fields["image"].widget.__class__.__name__
        )


class ProcessImagefieldsTest(TransactionTestCase):
    def tearDown(self):
        BaseTest._rmtree(self)

    def test_process_imagefields_forkserver(self):
        """process_imagefields works with start methods which do not fork"""
        WebsafeImage.objects.create(image="python-logo.jpg")
        WebsafeImage.objects.create(image="cmyk.jpg")
        BaseTest._rmtree(self)

        with patch(
            "imagefield.management.commands.process_imagefields.mp",
            mp.get_context("forkserver"),
        ):
            call_command(
                "process_imagefields",
                "testapp.websafeimage.image",
                force=True,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )

        self.assertEqual(
            contents("__processed__"),
            [
                "cmyk-24f8702383e7.jpg",
                "python-logo-24f8702383e7.jpg",
                "python-logo-2ebc6e32bcdb.jpg",
            ],
        )
