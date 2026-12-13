// Public UI Demo settings live only in this browser instance.
export type MockOperationProfile={error_rate_per_mille:number;base_time_ms:number;throughput_bytes_per_second:number;jitter_ms:number};
export type MockRuntimeSettings={profile_id:string;revision:number;enabled:boolean;default_image_size_bytes:number;operations:Record<'erase'|'program'|'verify'|'read',MockOperationProfile>;seed:{mode:'auto'|'fixed';fixed_seed:number|null}};
const op=(base:number):MockOperationProfile=>({error_rate_per_mille:0,base_time_ms:base,throughput_bytes_per_second:64*1024*1024,jitter_ms:0});
let settings:MockRuntimeSettings={profile_id:'browser-demo',revision:1,enabled:true,default_image_size_bytes:65536,operations:{erase:op(150),program:op(250),verify:op(150),read:op(150)},seed:{mode:'auto',fixed_seed:null}};
export async function getMockRuntimeSettings(_apiBase:string):Promise<MockRuntimeSettings>{return structuredClone(settings)}
export async function updateMockRuntimeSettings(_apiBase:string,draft:MockRuntimeSettings):Promise<MockRuntimeSettings>{settings=structuredClone({...draft,profile_id:settings.profile_id,revision:settings.revision+1});return structuredClone(settings)}
