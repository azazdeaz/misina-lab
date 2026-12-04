//! The images a part's material reads: as the viewer draws them, and as the
//! document carries them.

use anyhow::anyhow;
use base64::Engine;
use bevy::asset::RenderAssetUsages;
use bevy::image::{ImageAddressMode, ImageFilterMode, ImageSampler, ImageSamplerDescriptor};
use bevy::prelude::*;
use bevy::render::render_resource::{Extent3d, TextureDimension, TextureFormat};

use super::doc::ImageEntry;

/// An image as rows of RGB texels, the image's pixels: the top row first,
/// each row from left to right.
#[derive(Clone, Debug, PartialEq)]
pub struct Pixels {
    pub width: usize,
    pub height: usize,
    /// `width * height` texels, 8 bits a channel.
    pub rgb: Vec<[u8; 3]>,
    /// Whether the image repeats along u and along v. Where it does not, its
    /// edge texels extend.
    pub repeat: [bool; 2],
}

/// The images a part is given on top of its [`Surface`](super::Surface),
/// read through its mesh's texture coordinates: see
/// [`Library::paint`](super::Library::paint).
#[derive(Clone, Debug, Default)]
pub struct Maps {
    /// The surface's colour, in place of the part's one colour. Its texels
    /// are sRGB, as an image file stores them, where a [`Surface`](super::Surface)'s
    /// colour is linear.
    pub color: Option<Pixels>,
    /// Relief too fine for the mesh: the way the surface faces at each
    /// texel, as a tangent-space normal in the OpenGL convention. Red is the
    /// component along u, green the one toward the image's top and blue the
    /// one out of the surface, each from -1 to 1 over 0 to 255, so a flat
    /// texel is (128, 128, 255).
    pub normal: Option<Pixels>,
}

/// `pixels` as the image the viewer draws, with every smaller copy a
/// renderer reads where the image is drawn small. `srgb` for an image of
/// colours, which are stored encoded, and not for one of numbers.
///
/// Panics if `pixels` has no texels, or not `width * height` of them.
pub(super) fn image(pixels: &Pixels, srgb: bool) -> Image {
    let (mut width, mut height) = (pixels.width, pixels.height);
    assert!(width > 0 && height > 0, "a {width} by {height} image");
    assert_eq!(
        pixels.rgb.len(),
        width * height,
        "texels of a {width} by {height} image"
    );
    // A copy averages light, not the numbers stored: colours are decoded
    // first, as the renderer decodes them, or a speckled image's copies
    // come out darker than it.
    let decode: [f32; 256] = std::array::from_fn(|value| {
        let value = value as f32 / 255.0;
        if srgb {
            Srgba::gamma_function(value)
        } else {
            value
        }
    });
    let encode = |value: f32| {
        let value = if srgb {
            Srgba::gamma_function_inverse(value)
        } else {
            value
        };
        (value * 255.0).round() as u8
    };
    let mut data: Vec<u8> = (pixels.rgb.iter())
        .flat_map(|&[r, g, b]| [r, g, b, 255])
        .collect();
    // Each copy is made from the bytes of the one before, so no level is
    // ever held as floats.
    let (mut level, mut levels) = (0, 1);
    while width > 1 || height > 1 {
        let (half_width, half_height) = ((width / 2).max(1), (height / 2).max(1));
        let from = &data[level..];
        let copy: Vec<u8> = (0..half_width * half_height)
            .flat_map(|n| {
                let mut mean = [0.0; 3];
                for (row, down) in footprint(n / half_width, height, half_height) {
                    for (column, across) in footprint(n % half_width, width, half_width) {
                        let texel = &from[(row * width + column) * 4..][..3];
                        for (sum, &value) in mean.iter_mut().zip(texel) {
                            *sum += down * across * decode[value as usize];
                        }
                    }
                }
                let [r, g, b] = mean.map(encode);
                [r, g, b, 255]
            })
            .collect();
        level = data.len();
        data.extend(copy);
        (width, height) = (half_width, half_height);
        levels += 1;
    }

    let format = if srgb {
        TextureFormat::Rgba8UnormSrgb
    } else {
        TextureFormat::Rgba8Unorm
    };
    let mut image = Image::new_uninit(
        Extent3d {
            width: pixels.width as u32,
            height: pixels.height as u32,
            depth_or_array_layers: 1,
        },
        TextureDimension::D2,
        format,
        // The export reads the pixels back, so they stay in the main world.
        RenderAssetUsages::default(),
    );
    image.data = Some(data);
    image.texture_descriptor.mip_level_count = levels;
    let address = |repeats| {
        if repeats {
            ImageAddressMode::Repeat
        } else {
            ImageAddressMode::ClampToEdge
        }
    };
    image.sampler = ImageSampler::Descriptor(ImageSamplerDescriptor {
        address_mode_u: address(pixels.repeat[0]),
        address_mode_v: address(pixels.repeat[1]),
        mag_filter: ImageFilterMode::Linear,
        min_filter: ImageFilterMode::Linear,
        mipmap_filter: ImageFilterMode::Linear,
        // A curved part is seen edge-on round its rim.
        anisotropy_clamp: 8,
        ..default()
    });
    image
}

/// The texels along a side `from` texels long that texel `at` of its copy,
/// `to` texels long, covers, each with the share of that texel it makes up:
/// a half each where the side halves evenly. Where it is odd, a texel is
/// shared between two, so none is dropped: a side of 5 halved to 2 gives
/// two fifths, two fifths and a fifth.
fn footprint(at: usize, from: usize, to: usize) -> impl Iterator<Item = (usize, f32)> {
    let scale = from as f32 / to as f32;
    let (start, end) = (at as f32 * scale, (at + 1) as f32 * scale);
    (start as usize..(end.ceil() as usize).min(from)).map(move |texel| {
        let covered = end.min(texel as f32 + 1.0) - start.max(texel as f32);
        (texel, covered / scale)
    })
}

/// The document's entry for `image`: its largest level as a PNG file, and
/// where it repeats.
pub(super) fn entry(name: &str, image: &Image) -> anyhow::Result<ImageEntry> {
    let (width, height) = (image.width(), image.height());
    let texels = (width * height) as usize;
    let rgb: Vec<u8> = (image.data.as_ref())
        .filter(|data| data.len() >= texels * 4)
        .ok_or_else(|| anyhow!("image `{name}` holds no pixels"))?[..texels * 4]
        .as_chunks::<4>()
        .0
        .iter()
        .flat_map(|&[r, g, b, _]| [r, g, b])
        .collect();
    let mut file = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut file, width, height);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.write_header()?.write_image_data(&rgb)?;
    }
    let repeat = match &image.sampler {
        ImageSampler::Descriptor(sampler) => [sampler.address_mode_u, sampler.address_mode_v]
            .map(|mode| matches!(mode, ImageAddressMode::Repeat)),
        ImageSampler::Default => [false; 2],
    };
    Ok(ImageEntry {
        name: name.to_string(),
        png: base64::engine::general_purpose::STANDARD.encode(file),
        repeat,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pixels() -> Pixels {
        Pixels {
            width: 4,
            height: 2,
            rgb: (0..8).map(|n| [n * 30, 255 - n * 30, n]).collect(),
            repeat: [true, false],
        }
    }

    /// The viewer draws a part small more often than large, and an image
    /// with no smaller copies shimmers there.
    #[test]
    fn an_image_carries_every_smaller_copy_of_itself() {
        let image = image(&pixels(), true);
        assert_eq!(image.texture_descriptor.mip_level_count, 3);
        // 4 by 2, 2 by 1 and 1 by 1 texels of four channels.
        assert_eq!(image.data.unwrap().len(), (8 + 2 + 1) * 4);
    }

    /// A copy's texel is the mean of all it covers: the two by two at its
    /// place, and the odd one at the end of a row too. Two black texels and a
    /// white one are a third of the way to white in light, which is 156
    /// stored as sRGB. The mean of the numbers, 85, is right only for an
    /// image of numbers.
    #[test]
    fn a_copy_is_the_mean_of_the_texels_it_covers() {
        // 4 by 4 numbers, 4 apart, so that every mean is whole.
        let grid = Pixels {
            width: 4,
            height: 4,
            rgb: (0..16).map(|n| [4 * n; 3]).collect(),
            repeat: [false; 2],
        };
        let data = image(&grid, false).data.unwrap();
        let reds: Vec<u8> = data[16 * 4..20 * 4].iter().step_by(4).copied().collect();
        assert_eq!(reds, [10, 18, 42, 50]);

        let speckled = Pixels {
            width: 3,
            height: 1,
            rgb: vec![[0; 3], [0; 3], [255; 3]],
            repeat: [false; 2],
        };
        for (srgb, mean) in [(true, 156), (false, 85)] {
            let data = image(&speckled, srgb).data.unwrap();
            assert_eq!(data[12..], [mean, mean, mean, 255], "srgb: {srgb}");
        }
    }

    #[test]
    fn the_document_carries_the_pixels_the_viewer_draws() {
        let entry = entry("Box_0_color", &image(&pixels(), true)).unwrap();
        assert_eq!(entry.repeat, [true, false]);

        let file = base64::engine::general_purpose::STANDARD
            .decode(entry.png)
            .unwrap();
        let mut reader = png::Decoder::new(std::io::Cursor::new(file))
            .read_info()
            .unwrap();
        let mut rgb = vec![0; reader.output_buffer_size().unwrap()];
        let info = reader.next_frame(&mut rgb).unwrap();
        assert_eq!((info.width, info.height), (4, 2));
        assert_eq!(info.color_type, png::ColorType::Rgb);
        assert_eq!(rgb, pixels().rgb.concat());
    }
}
