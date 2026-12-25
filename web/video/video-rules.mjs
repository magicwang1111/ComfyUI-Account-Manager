// Local VIDEO inputs only. All durations are seconds. Omit total for per-clip limits.
// Rows with the same class_type are evaluated in order. Unknown modes keep the original clip.
export const videoRules = [
    // The preprocessing plugin validates the source before caption detection and masking.
    {node:'Video Preprocess Validate', field:/^video$/, min:2, max:15},
    {node:'Wan 3.0 API Reference To Video', field:/^reference_video_[1-5]$/, min:2, max:15, total:15},
    {node:'HappyWan Preview Reference To Video', field:/^video_\d+$/, min:2, max:45, total:45},

    // Ark CreateVideoGenerationTask, reference_video. 2.5 and 2.6 share the Omni loader.
    {node:'ComfyUI-Seedance Multimodal-to-Video', field:/^video_[1-3]$/, min:2, max:15, total:15},
    {node:'ComfyUI-Seedance Asset Model-to-Video', field:/^reference_video$/, min:2, max:15},
    {node:'ComfyUI-Seedance First-Frame-to-Video', field:/^reference_video$/, when:{model:/^doubao-seedance-2-0-/}, min:2, max:15},
    {node:'ComfyUI-Seedance 2.5 Omni-to-Video', field:/^video_(0[1-9]|10)$/, min:2, max:30, total:30},

    // Kling 4.5 Preview has image and draft inputs only. Asset creation forbids automatic trimming.
    {node:'Comfyui-Kling-Wrapper Kling 4.0 OmniVideo', field:/^(base_video|feature_video(_[1-5])?)$/, min:3, max:30, total:30},
    {node:'Comfyui-Kling-Wrapper Multi Modal Video Edit', field:/^reference_video_input$/, when:{model:/^kling-v3-omni$/}, min:3, max:10},
    {node:'Comfyui-Kling-Wrapper Motion Control', field:/^reference_video_input$/, when:{character_orientation:/^image$/}, min:3, max:10},
    {node:'Comfyui-Kling-Wrapper Motion Control', field:/^reference_video_input$/, when:{character_orientation:/^video$/}, min:3, max:30},
    {node:'Comfyui-Kling-Wrapper Clothing Dupe', field:/^source_video$/, min:5, max:180},
    {node:'MiniMax H3 Content Builder', field:/^video_[1-3]$/, min:2, max:15},
    {node:'MiniMax H3 Regenerate 2K', field:/^base_video$/, min:2, max:15},

    // ComfyUI partner nodes. See comfy_api_nodes/nodes_<provider>.py input validators.
    {node:'ByteDance2ReferenceNodeV2', field:/^model\.reference_videos\.video_(?:[1-9]|10)$/, when:{model:/^Seedance 2\.5( Draft)?$/}, min:1.8, max:30, total:30},
    {node:'ByteDance2ReferenceNodeV2', field:/^model\.reference_videos\.video_[1-3]$/, when:{model:/^Seedance 2\.0( Fast| Mini)?$/}, min:1.8, max:15, total:15},
    {node:'ByteDance2ReferenceNode', field:/^model\.reference_videos\.video_(?:[1-9]|10)$/, when:{model:/^Seedance 2\.5( Draft)?$/}, min:1.8, max:30, total:30},
    {node:'ByteDance2ReferenceNode', field:/^model\.reference_videos\.video_[1-3]$/, when:{model:/^Seedance 2\.0( Fast| Mini)?$/}, min:1.8, max:15, total:15},
    {node:'WanReferenceVideoApi', field:/^reference_videos\.character[1-3]$/, min:2, max:30},
    {node:'Wan3ReferenceToVideoApi', field:/^model\.reference_videos\.video[1-5]$/, min:2, max:15, total:15},
    {node:'KlingMotionControl', field:/^reference_video$/, when:{character_orientation:/^image$/}, min:3, max:10},
    {node:'KlingMotionControl', field:/^reference_video$/, when:{character_orientation:/^video$/}, min:3, max:30},
    {node:'KlingOmniProVideoToVideoNode', field:/^reference_video$/, min:3, max:10},
    {node:'KlingOmniProEditVideoNode', field:/^video$/, min:3, max:10},
    {node:'KlingLipSyncAudioToVideoNode', field:/^video$/, min:2, max:10},
    {node:'KlingLipSyncTextToVideoNode', field:/^video$/, min:2, max:10},
    {node:'Wan2VideoContinuationApi', field:/^first_clip$/, min:2, max:10},
    {node:'Wan2VideoEditApi', field:/^video$/, min:2, max:10},
    {node:'HappyHorseVideoEditApi', field:/^video$/, min:3, max:60},
    {node:'GrokVideoEditNode', field:/^video$/, min:1, max:8.7},
    {node:'GrokVideoExtendNode', field:/^video$/, min:2, max:15},
    {node:'ViduExtendVideoNode', field:/^video$/, min:4, max:55},
    {node:'RunwayAleph2VideoToVideoNode', field:/^video$/, min:2, max:30},
    {node:'FluxVideoEditNode', field:/^video$/, min:16.5/24, max:361/24},
];
