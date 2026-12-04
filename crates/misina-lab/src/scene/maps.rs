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
pub(super) fn image(pixels: &Pixels, srgb: bool) -> Image {
    let (mut width, mut height) = (pixels.width, pixels.height);
    let texels = pixels.rgb.iter().flat_map(|[r, g, b]| [*r, *g, *b, 255]);
    let mut data: Vec<u8> = texels.collect();
    let (mut level, mut levels) = (0, 1);
    // ponytail: the copies average encoded colours, which leaves them a
    // little dark; average them decoded if a far-off part looks dull.
    while width > 1 || height > 1 {
        let (half_width, half_height) = ((width / 2).max(1), (height / 2).max(1));
        let from = &data[level..];
        let copy: Vec<u8> = (0..half_width * half_height * 4)
            .map(|n| {
                let (row, column, channel) = (n / 4 / half_width, n / 4 % half_width, n % 4);
                // The four texels this one covers, or the two of a level
                // that is one texel wide or high.
                let at = |down: usize, across: usize| {
                    let (row, column) = (
                        (2 * row + down).min(height - 1),
                        (2 * column + across).min(width - 1),
                    );
                    from[(row * width + column) * 4 + channel] as u32
                };
                ((at(0, 0) + at(0, 1) + at(1, 0) + at(1, 1) + 2) / 4) as u8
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

/// The document's entry for `image`: its largest level as a PNG file, and
/// where it repeats.
pub(super) fn entry(name: &str, image: &Image) -> anyhow::Result<ImageEntry> {
    let (width, height) = (image.width(), image.height());
    let texels = (width * height) as usize;
    let rgb: Vec<u8> = (image.data.as_ref())
        .filter(|data| data.len() >= texels * 4)
        .ok_or_else(|| anyhow!("image `{name}` holds no pixels"))?[..texels * 4]
        .chunks_exact(4)
        .flat_map(|texel| [texel[0], texel[1], texel[2]])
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
        let data = image.data.as_ref().unwrap();
        // 4 by 2, 2 by 1 and 1 by 1 texels of four channels.
        assert_eq!(data.len(), (8 + 2 + 1) * 4);
        // The first texel of the second level is the mean of the four it
        // covers: texels 0, 1, 4 and 5.
        let mean = |channel: usize| {
            let sum: u32 = [0, 1, 4, 5]
                .map(|n| pixels().rgb[n][channel] as u32)
                .iter()
                .sum();
            ((sum + 2) / 4) as u8
        };
        assert_eq!(data[32..36], [mean(0), mean(1), mean(2), 255]);
        // And the last level's one texel is the mean of the level before
        // it, not of the first.
        let last = |channel: usize| {
            (data[32 + channel] as u32 + data[36 + channel] as u32).div_ceil(2) as u8
        };
        assert_eq!(data[40..44], [last(0), last(1), last(2), 255]);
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
